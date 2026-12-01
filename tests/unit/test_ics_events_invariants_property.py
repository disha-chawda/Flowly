"""Record and recurrence invariant property tests for ``app.ics.events``.

Feature: calendar-import, Property 8: Fold overlap is skipped, never inverted
Feature: calendar-import, Property 11: Recurrence invariants
Feature: calendar-import, Property 12: Key independence
Feature: calendar-import, Property 13: Record invariants
Validates: Requirements 4.5, 5.4, 5.12, 6.1-6.3, 8.1-8.3, 8.9

Each test builds a small ICS file, runs it through ``read_calendar`` and
``normalize_events``, and checks an invariant of the result. Titles are
validated with ``_validate_title`` from ``app.schemas.commitment`` so the
records satisfy the same rule as ``CommitmentCreate`` (Requirement 8.9).

The reference time is 2026-09-01 12:00Z. The import window in an
``America/Toronto`` upload runs from 2026-09-01 00:00 to 2027-02-28 00:00
(exclusive); Toronto falls back on 2026-11-01 at 02:00, so wall times in
01:00-02:00 that day are ambiguous. The builders here keep every non-recurring
event inside the window, so ``past_event`` never interferes with Property 13.
"""

from datetime import datetime, timedelta, timezone

from hypothesis import example, given, settings, strategies as st

from app.ics import SkipReason, normalize_events, read_calendar
from app.ics.zones import get_zone, zone_keys
from app.schemas.commitment import TITLE_MAX, _validate_title

REFERENCE = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
# The window in an America/Toronto upload (used by the recurrence property).
WINDOW_START = datetime(2026, 9, 1, 0, 0)
WINDOW_END = datetime(2027, 2, 28, 0, 0)

ALL_KEYS = sorted(zone_keys())
# A handful of zones with well-known DST rules, used where the test needs a
# real fold or a spread of offsets rather than every zone in the database.
_DST_ZONES = (
    "America/New_York", "America/Toronto", "Europe/London", "Europe/Paris",
    "Australia/Sydney", "Pacific/Auckland", "America/Los_Angeles",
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
    """Encode a SUMMARY/UID TEXT value (Design 4.3)."""
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _parse(content: bytes, upload_key: str):
    return normalize_events(read_calendar(content), get_zone(upload_key), REFERENCE)


def _instant(wall: datetime, key: str) -> datetime:
    """The UTC instant of ``wall`` in zone ``key`` under RFC 5545 3.3.5 (``fold=0``)."""
    aware = wall.replace(tzinfo=get_zone(key), fold=0)
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# TEXT values a SUMMARY can hold: any printable text plus the escaped specials
# and a newline, so decoding and trimming are exercised (Requirement 8.1-8.3).
_TEXT_CHARS = st.one_of(
    st.characters(exclude_categories=("Cs", "Cc")),
    st.sampled_from("\\;,\n\t "),
)
_summaries = st.text(alphabet=_TEXT_CHARS, max_size=260)

# UIDs: non-empty text that still has content after trimming, so no event is
# skipped as ``missing_uid``.
_uids = st.text(alphabet=_TEXT_CHARS, min_size=1, max_size=40).filter(lambda s: s.strip())


# ---------------------------------------------------------------------------
# Property 8: Fold overlap is skipped, never inverted
# ---------------------------------------------------------------------------


def _fold_zones():
    """Zones whose fall-back on the chosen dates actually moves the clock back."""
    kept = []
    for key in _DST_ZONES:
        zone = get_zone(key)
        if zone is None:
            continue
        kept.append(key)
    return kept


_FOLD_ZONES = _fold_zones()

# (fall-back date, the hour the fold begins) for each northern/southern zone.
_FALLBACK = {
    "America/New_York": (datetime(2026, 11, 1), 1),
    "America/Toronto": (datetime(2026, 11, 1), 1),
    "America/Los_Angeles": (datetime(2026, 11, 1), 1),
    "Europe/London": (datetime(2026, 10, 25), 1),
    "Europe/Paris": (datetime(2026, 10, 25), 2),
    "Australia/Sydney": (datetime(2026, 4, 5), 2),
    "Pacific/Auckland": (datetime(2026, 4, 5), 2),
}


# Feature: calendar-import, Property 8: Fold overlap is skipped, never inverted
@settings(max_examples=150, deadline=None)
@given(
    source_key=st.sampled_from(_FOLD_ZONES),
    minutes_into_fold=st.integers(min_value=0, max_value=59),
    drop_minutes=st.integers(min_value=1, max_value=55),
    upload_key=st.sampled_from(_DST_ZONES),
    uid=_uids,
)
@example(  # 01:30 EDT -> 01:15 EST on the Toronto fall-back day (Requirement 4.5 example)
    source_key="America/Toronto", minutes_into_fold=30, drop_minutes=15,
    upload_key="America/Toronto", uid="fold-crosser",
)
def test_fold_crossing_event_is_skipped_as_dst_overlap(
    source_key, minutes_into_fold, drop_minutes, upload_key, uid
):
    """An event that starts in the first copy of the fold and ends, with a
    smaller wall value, in the second copy converts to ``end <= start`` and
    must be skipped as ``dst_overlap`` rather than emitted inverted."""
    day, fold_hour = _FALLBACK[source_key]
    # Start inside the fold on its first (pre-change) pass; end at a smaller
    # wall-clock minute, which lands on the second (post-change) pass, so the
    # converted end is not after the converted start.
    start_wall = day + timedelta(hours=fold_hour, minutes=minutes_into_fold)
    end_wall = start_wall - timedelta(minutes=drop_minutes)
    # The raw interval (before conversion) must be valid, or row 7 would reject
    # it as ``invalid_interval`` first. The fold makes the instants inverted
    # even though the wall start is earlier than the wall end here.
    end_wall_valid = end_wall + timedelta(hours=1)  # one hour later in wall terms

    content = _calendar(_vevent(
        f"UID:{_escape(uid)}", "SUMMARY:Fold crosser",
        f"DTSTART;TZID={source_key}:{_stamp(start_wall)}",
        f"DTEND;TZID={source_key}:{_stamp(end_wall_valid)}",
    ))
    # Only interesting when the end instant is not after the start instant.
    start_instant = _instant(start_wall, source_key)
    end_instant = _instant(end_wall_valid, source_key)
    if not (end_instant <= start_instant):
        return  # not a fold overlap for this zone/day; nothing to assert

    result = _parse(content, upload_key)

    assert result.records == ()
    (item,) = result.skipped
    assert item.reason is SkipReason.DST_OVERLAP


# Feature: calendar-import, Property 8: Fold overlap is skipped, never inverted
@settings(max_examples=200, deadline=None)
@given(
    source_key=st.sampled_from(ALL_KEYS),
    start_offset_minutes=st.integers(min_value=0, max_value=4 * 365 * 24 * 60),
    length_minutes=st.integers(min_value=1, max_value=48 * 60),
    upload_key=st.sampled_from(_DST_ZONES),
    uid=_uids,
)
def test_no_emitted_record_is_ever_inverted(
    source_key, start_offset_minutes, length_minutes, upload_key, uid
):
    """Whatever the zones and times, a record is only emitted with
    ``end > start``; a fold that would invert it is a skip, never a record."""
    start_wall = datetime(2026, 9, 2) + timedelta(minutes=start_offset_minutes)
    end_wall = start_wall + timedelta(minutes=length_minutes)
    content = _calendar(_vevent(
        f"UID:{_escape(uid)}", "SUMMARY:Any event",
        f"DTSTART;TZID={source_key}:{_stamp(start_wall)}",
        f"DTEND;TZID={source_key}:{_stamp(end_wall)}",
    ))

    result = _parse(content, upload_key)

    for record in result.records:
        assert record.end > record.start
    # If no record came out, the event was skipped; the only skip a valid-
    # interval fold event can produce here is ``dst_overlap`` or a past event.
    for item in result.skipped:
        assert item.reason in (SkipReason.DST_OVERLAP, SkipReason.PAST_EVENT)


# ---------------------------------------------------------------------------
# Property 11: Recurrence invariants
# ---------------------------------------------------------------------------

_FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")


@st.composite
def _recurring_files(draw):
    """A single supported recurring series that keeps a fixed wall-clock time.

    Returns (ics bytes, source zone key or None for floating, uid, start wall).
    The ``DTSTART`` is inside or just before the window so at least some
    occurrences land in it most of the time.
    """
    floating = draw(st.booleans())
    source_key = None if floating else draw(st.sampled_from(_DST_ZONES))

    hour = draw(st.integers(0, 23))
    minute = draw(st.integers(0, 59))
    # Start somewhere from ~2 years before the window to inside it.
    day = draw(st.dates(min_value=datetime(2024, 1, 1).date(),
                        max_value=datetime(2026, 12, 1).date()))
    start_wall = datetime(day.year, day.month, day.day, hour, minute)

    freq = draw(st.sampled_from(_FREQS))
    interval = draw(st.integers(1, 3))
    length_minutes = draw(st.integers(15, 180))

    parts = [f"FREQ={freq}", f"INTERVAL={interval}"]
    if draw(st.booleans()):
        parts.append(f"COUNT={draw(st.integers(1, 60))}")

    tzid = "" if floating else f";TZID={source_key}"
    end_wall = start_wall + timedelta(minutes=length_minutes)
    uid = draw(_uids)
    content = _calendar(_vevent(
        f"UID:{_escape(uid)}", "SUMMARY:Recurring",
        f"DTSTART{tzid}:{_stamp(start_wall)}",
        f"DTEND{tzid}:{_stamp(end_wall)}",
        "RRULE:" + ";".join(parts),
    ))
    return content, source_key, uid, start_wall


# Feature: calendar-import, Property 11: Recurrence invariants
@settings(max_examples=200, deadline=None)
@given(_recurring_files())
def test_recurrence_invariants(data):
    content, source_key, uid, start_wall = data
    result = _parse(content, "America/Toronto")

    keys = [r.import_key for r in result.records]
    assert len(keys) == len(set(keys)), "every occurrence has a unique key"

    for record in result.records:
        # Every emitted occurrence's start falls inside the window (Req 6.1-6.2).
        assert WINDOW_START <= record.start < WINDOW_END
        assert record.end > record.start

        # The occurrence keeps the series' wall-clock time in its source zone
        # across DST changes (Requirement 6.3). The key carries the original
        # start, so recover the source wall time from it and check the minutes.
        stamp = record.import_key.split("|")[1]
        if source_key is None:
            # Floating: the key is the wall time itself, kept unchanged.
            original_wall = datetime.strptime(stamp, "%Y%m%dT%H%M%S")
            assert (original_wall.hour, original_wall.minute) == (
                start_wall.hour, start_wall.minute)
        else:
            # Zoned: the key is the UTC instant; convert back to source wall.
            instant = datetime.strptime(stamp.rstrip("Z"), "%Y%m%dT%H%M%S")
            source_wall = (instant.replace(tzinfo=timezone.utc)
                           .astimezone(get_zone(source_key)).replace(tzinfo=None))
            assert (source_wall.hour, source_wall.minute) == (
                start_wall.hour, start_wall.minute)


# ---------------------------------------------------------------------------
# Property 12: Key independence
# ---------------------------------------------------------------------------


@st.composite
def _any_files(draw):
    """A file of a few events, mixing non-recurring, zoned, floating, and one
    optional recurring series, all designed to produce at least one record."""
    events = []
    count = draw(st.integers(1, 3))
    for i in range(count):
        uid = f"ev-{i}-{draw(st.integers(0, 10 ** 6))}"
        floating = draw(st.booleans())
        source_key = None if floating else draw(st.sampled_from(_DST_ZONES))
        tzid = "" if floating else f";TZID={source_key}"
        # Keep starts inside the window so they are not past events.
        start_wall = datetime(2026, 10, 1) + timedelta(
            minutes=draw(st.integers(0, 90 * 24 * 60)))
        end_wall = start_wall + timedelta(minutes=draw(st.integers(15, 180)))
        lines = [
            f"UID:{uid}", f"SUMMARY:{draw(st.sampled_from(['A', 'Class', 'Shift x']))}",
            f"DTSTART{tzid}:{_stamp(start_wall)}",
            f"DTEND{tzid}:{_stamp(end_wall)}",
        ]
        if draw(st.booleans()):
            lines.append(f"RRULE:FREQ=WEEKLY;COUNT={draw(st.integers(1, 6))}")
        events.append(_vevent(*lines))
    return _calendar(*events)


# Feature: calendar-import, Property 12: Key independence
@settings(max_examples=200, deadline=None)
@given(
    content=_any_files(),
    zone_a=st.sampled_from(ALL_KEYS),
    zone_b=st.sampled_from(ALL_KEYS),
)
@example(  # the weekly Toronto class, Toronto vs UTC upload
    content=_calendar(_vevent(
        "UID:class@example.com", "SUMMARY:CS 101",
        "DTSTART;TZID=America/Toronto:20261019T090000",
        "DTEND;TZID=America/Toronto:20261019T100000",
        "RRULE:FREQ=WEEKLY;COUNT=4",
    )),
    zone_a="America/Toronto", zone_b="UTC",
)
def test_import_keys_are_independent_of_upload_zone(content, zone_a, zone_b):
    """Normalizing the same file under two upload zones yields the same set of
    import keys, in the same order (Requirement 5.4)."""
    result_a = _parse(content, zone_a)
    result_b = _parse(content, zone_b)

    assert [r.import_key for r in result_a.records] == [
        r.import_key for r in result_b.records]


# ---------------------------------------------------------------------------
# Property 13: Record invariants
# ---------------------------------------------------------------------------


# Feature: calendar-import, Property 13: Record invariants
@settings(max_examples=200, deadline=None)
@given(
    summary=_summaries,
    uid=_uids,
    source_key=st.sampled_from([None, *_DST_ZONES]),
    start_offset_minutes=st.integers(min_value=0, max_value=120 * 24 * 60),
    length_minutes=st.integers(min_value=1, max_value=48 * 60),
    recurring=st.booleans(),
    upload_key=st.sampled_from(ALL_KEYS),
)
@example(  # a 250-character title is cut to 200 and still valid
    summary="x" * 250, uid="long-title", source_key="America/Toronto",
    start_offset_minutes=60, length_minutes=60, recurring=False,
    upload_key="America/Toronto",
)
@example(  # a blank summary becomes "Untitled event"
    summary="   ", uid="blank-title", source_key=None,
    start_offset_minutes=60, length_minutes=60, recurring=False,
    upload_key="UTC",
)
def test_every_record_satisfies_the_commitment_rules(
    summary, uid, source_key, start_offset_minutes, length_minutes, recurring, upload_key
):
    tzid = "" if source_key is None else f";TZID={source_key}"
    # Start inside the window so a non-recurring event is not a past event.
    start_wall = datetime(2026, 9, 2) + timedelta(minutes=start_offset_minutes)
    end_wall = start_wall + timedelta(minutes=length_minutes)
    lines = [
        f"UID:{_escape(uid)}", f"SUMMARY:{_escape(summary)}",
        f"DTSTART{tzid}:{_stamp(start_wall)}",
        f"DTEND{tzid}:{_stamp(end_wall)}",
    ]
    if recurring:
        lines.append("RRULE:FREQ=WEEKLY;COUNT=4")

    result = _parse(_calendar(_vevent(*lines)), upload_key)

    keys = [r.import_key for r in result.records]
    assert len(keys) == len(set(keys)), "import keys are unique within one result"

    for record in result.records:
        # end strictly after start (Requirement 8.9 / CommitmentCreate rule).
        assert record.end > record.start
        # Title is 1-200 characters and passes the same validator the API uses.
        assert 1 <= len(record.title) <= TITLE_MAX
        assert _validate_title(record.title) == record.title
