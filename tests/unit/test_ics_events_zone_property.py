"""File-level property tests for time-zone handling in ``app.ics.events``.

Feature: calendar-import, Property 2: Floating invariance
Feature: calendar-import, Property 3: Zone equivalence
Feature: calendar-import, Property 4: Windows name equivalence
Feature: calendar-import, Property 5: Unmappable names are skipped
Validates: Requirements 3.2-3.5, 3.10, 4.6

Each test builds a small ICS file, runs it through ``read_calendar`` and
``normalize_events``, and compares the results. The reference time is
2026-01-15 12:00Z and every generated event starts on or after 2026-01-20, so
no event is skipped as ``past_event`` in any upload zone (window starts are
2026-01-14 to 2026-01-16 depending on the zone).
"""

from datetime import datetime, timedelta, timezone

from hypothesis import example, given, settings, strategies as st

from app.ics import SkipReason, normalize_events, read_calendar
from app.ics.windows_zones import WINDOWS_TO_IANA
from app.ics.zones import get_zone, zone_keys

REFERENCE = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
ALL_KEYS = sorted(zone_keys())
WINDOWS_NAMES = sorted(WINDOWS_TO_IANA)

# Dates with DST changes in common zones (US, EU, southern hemisphere), so
# wall times in gaps and folds are drawn often, not just by chance.
_DST_DATES = (
    datetime(2026, 3, 8), datetime(2026, 11, 1),  # North America
    datetime(2026, 3, 29), datetime(2026, 10, 25),  # Europe
    datetime(2026, 4, 5), datetime(2026, 10, 4),  # Australia
    datetime(2026, 9, 27),  # New Zealand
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


def _tzid_param(name: str, quoted: bool) -> str:
    # Unquoted parameter values cannot contain ``;``, ``:``, ``,`` or ``"``.
    if quoted or any(c in name for c in ';:,'):
        return f'TZID="{name}"'
    return f"TZID={name}"


def _parse(content: bytes, upload_key: str):
    return normalize_events(read_calendar(content), get_zone(upload_key), REFERENCE)


def _instant(wall: datetime, key: str) -> datetime:
    """The UTC instant of ``wall`` in zone ``key`` under RFC 5545 3.3.5 (``fold=0``)."""
    aware = wall.replace(tzinfo=get_zone(key), fold=0)
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_minutes = st.integers(min_value=0, max_value=4 * 365 * 24 * 60)


@st.composite
def _wall_times(draw) -> datetime:
    """A wall time from 2026-01-20 on, often near 00:00-04:00 on a DST change day."""
    if draw(st.booleans()):
        day = draw(st.sampled_from(_DST_DATES))
        return day + timedelta(minutes=draw(st.integers(0, 4 * 60 - 1)))
    return datetime(2026, 1, 20) + timedelta(minutes=draw(_minutes))


_lengths = st.integers(min_value=1, max_value=48 * 60).map(lambda m: timedelta(minutes=m))
_upload_keys = st.sampled_from(ALL_KEYS)


@st.composite
def _mixed_case(draw, name: str) -> str:
    flags = draw(st.lists(st.booleans(), min_size=len(name), max_size=len(name)))
    return "".join(c.upper() if up else c.lower() for c, up in zip(name, flags))


def _resolves(value: str) -> bool:
    """Requirement 3.3, written from the spec rather than with ``resolve_tzid``."""
    name = value.strip().strip('"').strip()
    return name in zone_keys() or name.lower() in WINDOWS_TO_IANA


_free_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp"),
                           blacklist_characters='"'),
    max_size=40,
)


@st.composite
def _near_misses(draw) -> str:
    """Strings shaped like real zone names that still must not resolve."""
    key = draw(st.sampled_from(ALL_KEYS))
    windows = draw(st.sampled_from(WINDOWS_NAMES))
    return draw(st.sampled_from([
        f"/mozilla.org/20050126_1/{key}",
        f"/{key}",
        f"{key}/x",
        key.replace("/", " "),
        key.replace("/", "-"),
        f"(UTC-05:00) {windows}",
        f"{windows} (custom)",
        windows.replace(" ", "_"),
        windows.replace(" standard time", " time"),
    ]))


_unmappable = st.one_of(_free_text, _near_misses()).filter(lambda name: not _resolves(name))


# ---------------------------------------------------------------------------
# Property 2: Floating invariance
# ---------------------------------------------------------------------------


# Feature: calendar-import, Property 2: Floating invariance
@settings(max_examples=200, deadline=None)
@given(
    wall=_wall_times(),
    length=_lengths,
    use_duration=st.booleans(),
    zone_a=_upload_keys,
    zone_b=_upload_keys,
)
# 02:30 on 2026-03-08 is nonexistent in New York, 01:30 on 2026-11-01 is
# ambiguous there; floating times are never adjusted (Requirement 4.6).
@example(wall=datetime(2026, 3, 8, 2, 30), length=timedelta(hours=1), use_duration=False,
         zone_a="America/New_York", zone_b="Asia/Tokyo")
@example(wall=datetime(2026, 11, 1, 1, 30), length=timedelta(minutes=30), use_duration=True,
         zone_a="America/New_York", zone_b="Pacific/Kiritimati")
def test_floating_times_are_identical_in_any_upload_zone(wall, length, use_duration,
                                                        zone_a, zone_b):
    end_line = (f"DURATION:PT{int(length.total_seconds()) // 60}M" if use_duration
                else f"DTEND:{_stamp(wall + length)}")
    content = _calendar(_vevent("UID:floating-1", "SUMMARY:Lecture",
                                f"DTSTART:{_stamp(wall)}", end_line))

    result_a = _parse(content, zone_a)
    result_b = _parse(content, zone_b)

    assert result_a == result_b
    assert result_a.skipped == ()
    (record,) = result_a.records
    assert (record.start, record.end) == (wall, wall + length)


# ---------------------------------------------------------------------------
# Property 3: Zone equivalence
# ---------------------------------------------------------------------------


# Feature: calendar-import, Property 3: Zone equivalence
@settings(max_examples=200, deadline=None)
@given(
    source_key=st.sampled_from(ALL_KEYS),
    wall=_wall_times(),
    length=_lengths,
    upload_key=_upload_keys,
)
@example(source_key="America/New_York", wall=datetime(2026, 3, 8, 2, 30),
         length=timedelta(hours=2), upload_key="America/New_York")
@example(source_key="America/New_York", wall=datetime(2026, 11, 1, 1, 30),
         length=timedelta(hours=2), upload_key="Europe/London")
def test_tzid_time_and_equivalent_utc_instant_give_same_result(source_key, wall, length,
                                                               upload_key):
    end_wall = wall + length
    zoned = _calendar(_vevent(
        "UID:z-1", "SUMMARY:Shift",
        f"DTSTART;TZID={source_key}:{_stamp(wall)}",
        f"DTEND;TZID={source_key}:{_stamp(end_wall)}",
    ))
    utc = _calendar(_vevent(
        "UID:z-1", "SUMMARY:Shift",
        f"DTSTART:{_stamp(_instant(wall, source_key))}Z",
        f"DTEND:{_stamp(_instant(end_wall, source_key))}Z",
    ))

    zoned_result = _parse(zoned, upload_key)
    utc_result = _parse(utc, upload_key)

    assert zoned_result == utc_result
    for record in zoned_result.records:
        expected_start = (_instant(wall, source_key).replace(tzinfo=timezone.utc)
                          .astimezone(get_zone(upload_key)).replace(tzinfo=None))
        assert record.start == expected_start


# ---------------------------------------------------------------------------
# Property 4: Windows name equivalence
# ---------------------------------------------------------------------------


@st.composite
def _windows_spellings(draw) -> tuple[str, str]:
    """(Windows name as written in the file, mapped IANA key)."""
    name = draw(st.sampled_from(WINDOWS_NAMES))
    written = draw(_mixed_case(name))
    padding = draw(st.sampled_from(["", " ", "  "]))
    if padding and draw(st.booleans()):
        written = f"{padding}{written}{padding}"
    return written, WINDOWS_TO_IANA[name]


# Feature: calendar-import, Property 4: Windows name equivalence
@settings(max_examples=300, deadline=None)
@given(
    spelling=_windows_spellings(),
    quoted=st.booleans(),
    wall=_wall_times(),
    length=_lengths,
    upload_key=_upload_keys,
)
@example(spelling=("Eastern Standard Time", "America/New_York"), quoted=True,
         wall=datetime(2026, 3, 2, 9, 0), length=timedelta(hours=1),
         upload_key="America/Toronto")
@example(spelling=("eastern STANDARD time", "America/New_York"), quoted=False,
         wall=datetime(2026, 3, 8, 2, 30), length=timedelta(hours=1),
         upload_key="Europe/Paris")
def test_windows_name_gives_same_records_as_mapped_iana_zone(spelling, quoted, wall, length,
                                                             upload_key):
    written, iana = spelling

    def build(tzid: str, quote: bool) -> bytes:
        param = _tzid_param(tzid, quote)
        single = _vevent(
            "UID:single-1", "SUMMARY:Meeting",
            f"DTSTART;{param}:{_stamp(wall)}",
            f"DTEND;{param}:{_stamp(wall + length)}",
        )
        series = _vevent(
            "UID:series-1", "SUMMARY:Weekly class",
            f"DTSTART;{param}:{_stamp(wall + timedelta(days=1))}",
            f"DTEND;{param}:{_stamp(wall + timedelta(days=1) + length)}",
            "RRULE:FREQ=WEEKLY;COUNT=4",
            f"EXDATE;{param}:{_stamp(wall + timedelta(days=8))}",
        )
        return _calendar(single, series)

    windows_result = _parse(build(written, quoted), upload_key)
    iana_result = _parse(build(iana, False), upload_key)

    assert windows_result == iana_result
    assert all(item.reason is not SkipReason.UNKNOWN_TIMEZONE
               for item in windows_result.skipped)


# ---------------------------------------------------------------------------
# Property 5: Unmappable names are skipped
# ---------------------------------------------------------------------------


# Feature: calendar-import, Property 5: Unmappable names are skipped
@settings(max_examples=300, deadline=None)
@given(
    tzid=_unmappable,
    quoted=st.booleans(),
    where=st.sampled_from(["DTSTART", "DTEND", "EXDATE"]),
    wall=_wall_times(),
    upload_key=_upload_keys,
)
@example(tzid="(UTC-05:00) Eastern Time (US & Canada)", quoted=True, where="DTSTART",
         wall=datetime(2026, 3, 2, 9, 0), upload_key="America/Toronto")
@example(tzid="/mozilla.org/20050126_1/America/New_York", quoted=False, where="DTEND",
         wall=datetime(2026, 3, 2, 9, 0), upload_key="America/Toronto")
def test_unmappable_tzid_is_skipped_as_unknown_timezone(tzid, quoted, where, wall,
                                                        upload_key):
    bad = _tzid_param(tzid, quoted)
    good = "TZID=America/Toronto"
    lines = [
        "UID:bad-1", "SUMMARY:Unknown zone",
        f"DTSTART;{bad if where == 'DTSTART' else good}:{_stamp(wall)}",
        f"DTEND;{bad if where == 'DTEND' else good}:{_stamp(wall + timedelta(hours=1))}",
    ]
    if where == "EXDATE":
        lines += ["RRULE:FREQ=DAILY;COUNT=3",
                  f"EXDATE;{bad}:{_stamp(wall + timedelta(days=1))}"]

    result = _parse(_calendar(_vevent(*lines)), upload_key)

    assert result.records == ()
    (item,) = result.skipped
    assert item.reason is SkipReason.UNKNOWN_TIMEZONE
    assert item.uid == "bad-1"
    assert item.title == "Unknown zone"
