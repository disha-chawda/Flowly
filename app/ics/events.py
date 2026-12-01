"""VEVENT normalization: turn a ``CalendarDocument`` into import records (Design 4.5).

``normalize_events`` groups the file's events by UID into masters (no
``RECURRENCE-ID``) and overrides (with one), then walks masters and standalone
events in file order. Each event goes through the pipeline rows of Design 4.5,
and the first row that fails decides the skip reason:

====  ==========================================================  ====================
Row   Check                                                       Skip reason
====  ==========================================================  ====================
1     Event marked malformed by the reader                        ``malformed_event``
2     ``UID`` missing or blank                                    ``missing_uid``
3     ``STATUS:CANCELLED``                                        ``cancelled``
4     ``DTSTART`` missing / unparseable                           ``missing_start`` /
                                                                  ``malformed_event``
5     ``DTSTART`` is a DATE                                       ``all_day``
6     A ``TZID`` on a date property does not resolve              ``unknown_timezone``
7     End not after start, compared before conversion             ``invalid_interval``
8     ``RRULE`` present: recurring branch                         (see below)
      ``RDATE`` without ``RRULE``                                 ``unsupported_recurrence``
9     Convert start and end to upload-local time                  --
10    Non-recurring only: event ended before the window           (see below)
11    Converted end not after converted start                     ``dst_overlap``
12    Import key already emitted in this file                     ``duplicate``
13    Emit the record; over the record limit raises               --
====  ==========================================================  ====================

Rows 1-7 live in ``_prepare`` and are shared by every event. Rows 11-13 live in
``_Context.emit`` so recurring occurrences can reuse them. The non-recurring
path is ``_process_single`` (rows 9-13); the recurring path is
``_process_series`` (row 8, then rows 9 and 11-13 per occurrence).

An event with ``RDATE`` but no ``RRULE`` is skipped at row 8 as one
``unsupported_recurrence`` entry (Requirement 6.10), so rows 1-7 still take
precedence and it never reaches row 10. As for any skipped series, overrides
sharing its UID are dropped with it.

Row 10 (Requirement 6.13) applies only to non-recurring events: an event whose
upload-local end is at or before the window start is counted, not listed, and
never counts toward the record limit. When the count is above zero, one
``past_event`` aggregate is appended after all other parser skips
(Requirement 10.5).

Recurring series (Design 5.4)
-----------------------------

A master with an ``RRULE`` is expanded in its source wall time by
``recurrence.expand`` between ``lo`` and ``hi``: the window bounds converted to
the source zone, widened by 2 days. ``UNTIL``, ``EXDATE``, and ``RDATE`` are
converted to source wall time first. Each original start ``o`` gets the key
``R|<stamp>|<uid>``, where the stamp is the UTC instant of ``o`` for a zoned
series and the wall time for a floating one (Requirement 5.4).

Overrides (``RECURRENCE-ID``) are matched to originals by that key:

- A matched override replaces the occurrence. Its own rows 1-7 apply first
  (``cancelled``, ``all_day``, ...), and a skip drops the occurrence.
- An override with ``RANGE`` (``THISANDFUTURE``) is skipped as
  ``unsupported_recurrence`` and the occurrence imports unmodified
  (Requirement 6.9).
- Unmatched overrides are processed after the series as standalone
  occurrences with their own keys (Requirement 6.7). Overrides whose UID has no
  master in the file are processed the same way at their own position, and so
  are overrides of a non-recurring master (one with neither ``RRULE`` nor
  ``RDATE``).

Occurrences and overrides whose upload-local start falls outside the window
are dropped silently (Requirement 6.2), including skips they would have
produced. A supported series that yields no records and no skips gets one
``outside_window`` entry (Requirement 6.11).

Standard library only (Requirement 12.1).
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.ics.content import CalendarDocument, ContentProperty, EventComponent
from app.ics.recurrence import ExpansionBudget, expand
from app.ics.types import (
    ImportLimits,
    ImportRecord,
    InvalidCalendarError,
    ParseResult,
    SkippedItem,
    SkipReason,
)
from app.ics.values import (
    DateTimeValue,
    DurationValue,
    RuleSpec,
    UnsupportedRuleError,
    ValueParseError,
    parse_date_or_date_time,
    parse_date_or_date_time_list,
    parse_duration,
    parse_rrule,
    unescape_text,
)
from app.ics.zones import resolve_tzid, to_local, utc_zone

TITLE_MAX = 200  # same as ``TITLE_MAX`` in app/schemas/commitment.py (Requirement 8.3)
UNTITLED = "Untitled event"

# Date properties whose ``TZID`` must resolve (Design 4.5 row 6).
_ZONED_PROPERTIES = ("DTSTART", "DTEND", "EXDATE", "RDATE", "RECURRENCE-ID")

_MESSAGES = {
    SkipReason.MISSING_UID: "The event has no UID, so it cannot be matched on re-import.",
    SkipReason.CANCELLED: "Cancelled events are not imported.",
    SkipReason.MISSING_START: "The event has no start time (DTSTART).",
    SkipReason.ALL_DAY: "All-day events are not imported.",
    SkipReason.INVALID_INTERVAL: "The event's end is not after its start.",
    SkipReason.DST_OVERLAP: (
        "After the daylight-saving change, the event's end is not after its start."
    ),
    SkipReason.DUPLICATE: "An earlier event in this file has the same identifier.",
}

_RANGE_MESSAGE = (
    "Changes to this and all following occurrences (RANGE=THISANDFUTURE) are not "
    "supported; the series is imported without this change."
)

_RDATE_ONLY_MESSAGE = "The event has RDATE without an RRULE, which is not supported."

# Larger than the largest gap between two UTC offsets (26 hours), so no
# in-window occurrence is lost to zone differences (Design 5.4).
_EXPANSION_MARGIN = timedelta(days=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def normalize_events(
    doc: CalendarDocument,
    upload_zone: ZoneInfo,
    reference: datetime,
    limits: ImportLimits = ImportLimits(),
) -> ParseResult:
    """Turn the document's events into import records and skipped items.

    ``reference`` is the current instant and must be timezone-aware
    (Requirement 12.2); a naive value raises ``ValueError``. Raises
    ``InvalidCalendarError`` when the file would produce more than
    ``limits.max_records`` records (Requirement 2.6). Records and skips follow
    file order (Requirement 10.8).
    """
    if reference.tzinfo is None or reference.utcoffset() is None:
        raise ValueError("reference must be a timezone-aware datetime.")
    window_start = datetime.combine(reference.astimezone(upload_zone).date(), time.min)
    ctx = _Context(
        upload=upload_zone,
        limits=limits,
        window_start=window_start,
        window_end=window_start + timedelta(days=limits.window_days),
        budget=ExpansionBudget(limit=limits.max_examined_dates),
    )
    walk, overrides = _group(doc.events)
    for event in walk:
        _process(ctx, event, overrides)
    if ctx.past_events > 0:
        ctx.skipped.append(_past_event_item(ctx.past_events, window_start))
    return ParseResult(records=tuple(ctx.records), skipped=tuple(ctx.skipped))


def _past_event_item(count: int, window_start: datetime) -> SkippedItem:
    """The single ``past_event`` aggregate (Requirement 10.5)."""
    cutoff = window_start.strftime("%Y-%m-%d %H:%M")
    if count == 1:
        message = f"1 event ended before {cutoff} and was not imported."
    else:
        message = f"{count:,} events ended before {cutoff} and were not imported."
    return SkippedItem(uid=None, title=None, start=None, reason=SkipReason.PAST_EVENT,
                       message=message, count=count)


# ---------------------------------------------------------------------------
# Pipeline state
# ---------------------------------------------------------------------------


class _Skip(Exception):
    """Internal: stop processing one event (or occurrence) with this reason.

    Deliberately not a ``ValueError``, so it can never be confused with
    ``InvalidCalendarError`` or a value parse error.
    """

    def __init__(self, reason: SkipReason, message: str | None = None,
                 start: datetime | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.message = message if message is not None else _MESSAGES[reason]
        self.start = start


@dataclass(frozen=True)
class _Moment:
    """A wall time as written in the file plus its source zone (``None`` = floating)."""

    wall: datetime
    zone: ZoneInfo | None

    def instant(self) -> datetime:
        """The UTC instant of a zoned time, resolved with ``fold=0`` (RFC 5545 3.3.5)."""
        assert self.zone is not None
        return _instant(self.wall, self.zone)


@dataclass(frozen=True)
class _Prepared:
    """An event that passed rows 1-7.

    ``duration`` is set when the end came from ``DURATION`` rather than
    ``DTEND``; the recurring branch needs to know which (Design 5.4).
    """

    event: EventComponent
    uid: str
    title: str
    start: _Moment
    end: _Moment
    duration: DurationValue | None


@dataclass
class _Context:
    upload: ZoneInfo
    limits: ImportLimits
    window_start: datetime  # naive, upload zone
    window_end: datetime  # naive, upload zone; bounds recurrence expansion
    budget: ExpansionBudget  # file-wide examined-date budget for recurrence expansion
    records: list[ImportRecord] = field(default_factory=list)
    skipped: list[SkippedItem] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)
    past_events: int = 0  # row 10 count; reported as one aggregate entry

    def in_window(self, local: datetime) -> bool:
        """Whether an occurrence starting at ``local`` is inside the window (Requirement 6.2)."""
        return self.window_start <= local < self.window_end

    def skip(self, uid: str | None, title: str | None, skip: _Skip) -> None:
        self.skipped.append(
            SkippedItem(uid=uid, title=title, start=skip.start, reason=skip.reason,
                        message=skip.message)
        )

    def emit(self, key: str, uid: str, title: str, start: datetime, end: datetime) -> None:
        """Rows 11-13: reject fold overlaps and duplicate keys, then emit the record."""
        if end <= start:
            raise _Skip(SkipReason.DST_OVERLAP, start=start)
        if key in self.keys:
            raise _Skip(SkipReason.DUPLICATE, start=start)
        self.keys.add(key)
        self.records.append(ImportRecord(import_key=key, uid=uid, title=title, start=start,
                                         end=end))
        limit = self.limits.max_records
        if len(self.records) > limit:
            raise InvalidCalendarError(
                f"The file has more than {limit:,} events and occurrences to import; "
                f"the limit is {limit:,}."
            )


# ---------------------------------------------------------------------------
# Grouping and dispatch
# ---------------------------------------------------------------------------


def _group(
    events: tuple[EventComponent, ...],
) -> tuple[tuple[EventComponent, ...], dict[str, tuple[EventComponent, ...]]]:
    """Split events into the walk order and the overrides of each master's UID.

    The walk holds masters, standalone events, and overrides whose UID has no
    master in the file (handled at their own position; Design 4.5), all in file
    order. Overrides of a master are grouped by UID for the recurring branch.
    """
    master_uids = {_uid(e) for e in events if e.get("RECURRENCE-ID") is None}
    master_uids.discard(None)
    walk: list[EventComponent] = []
    overrides: dict[str, list[EventComponent]] = {}
    for event in events:
        uid = _uid(event)
        if event.get("RECURRENCE-ID") is not None and uid in master_uids:
            overrides.setdefault(uid, []).append(event)
        else:
            walk.append(event)
    return tuple(walk), {uid: tuple(group) for uid, group in overrides.items()}


def _process(
    ctx: _Context, event: EventComponent, overrides: dict[str, tuple[EventComponent, ...]]
) -> None:
    uid = _uid(event)
    title = _title(event)
    if event.get("RECURRENCE-ID") is not None:
        # Override with no master in this file, handled at its own position
        # as a standalone occurrence (Requirement 6.7; Design 4.5).
        _process_loose_override(ctx, event, None)
        return
    # Only the first master with a UID gets its overrides; a later master with
    # the same UID produces ``duplicate`` occurrences instead.
    own_overrides = overrides.pop(uid, ()) if uid is not None else ()
    recurring = event.get("RRULE") is not None
    rdate_only = not recurring and event.get("RDATE") is not None
    try:
        prepared = _prepare(event, uid, title)
        if recurring:
            _process_series(ctx, prepared, own_overrides)  # row 8
        elif rdate_only:
            raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE, _RDATE_ONLY_MESSAGE)  # row 8
        else:
            _process_single(ctx, prepared)
    except _Skip as skip:
        # A skipped series is one entry; its overrides go with it.
        ctx.skip(uid, title, skip)
    if not recurring and not rdate_only:
        # Overrides of a non-recurring master have nothing to replace.
        for override in own_overrides:
            _process_loose_override(ctx, override, None)


def _process_single(ctx: _Context, prepared: _Prepared) -> None:
    """Rows 9-13 for a non-recurring event."""
    start = _local(prepared.start, ctx.upload)
    end = _local(prepared.end, ctx.upload)
    if end <= ctx.window_start:  # row 10: past event (Requirement 6.13)
        ctx.past_events += 1
        return
    ctx.emit(f"S|{prepared.uid}", prepared.uid, prepared.title, start, end)


# ---------------------------------------------------------------------------
# Row 8: recurring series (Design 5.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Series:
    """What overrides need to know about their series: UID and source zone."""

    uid: str
    zone: ZoneInfo | None  # None = floating series


def _process_series(
    ctx: _Context, prepared: _Prepared, overrides: tuple[EventComponent, ...]
) -> None:
    """Expand one master and its overrides; rule problems raise ``_Skip`` for the series."""
    event = prepared.event
    zone = prepared.start.zone
    series = _Series(uid=prepared.uid, zone=zone)

    rule = _rule(event)
    until = _until(rule, zone)
    rdates = _rdates(event, zone)
    exdates = _exdates(event, zone)
    lo = _shift(_local_to_source_wall(ctx.window_start, ctx.upload, zone), -_EXPANSION_MARGIN)
    hi = _shift(_local_to_source_wall(ctx.window_end, ctx.upload, zone), _EXPANSION_MARGIN)
    try:
        originals = expand(rule, prepared.start.wall, lo, hi, until=until, budget=ctx.budget,
                           rdates=rdates, exdates=exdates)
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The recurring event's dates are beyond the supported dates.") from None

    before = (len(ctx.records), len(ctx.skipped))

    # Index overrides by the key of the occurrence they replace; the first one wins.
    by_key: dict[str, int] = {}
    for index, override in enumerate(overrides):
        try:
            key = _occurrence_key(_recurrence_moment(override, series), series.uid)
        except _Skip:
            continue  # handled with the unmatched overrides, which report the problem
        by_key.setdefault(key, index)

    consumed: set[int] = set()
    for original in originals:
        moment = _Moment(original, zone)
        try:
            key = _occurrence_key(moment, series.uid)
            original_local = _local(moment, ctx.upload)
        except _Skip as skip:
            ctx.skip(series.uid, prepared.title, skip)
            continue
        index = by_key.get(key)
        if index is not None:
            consumed.add(index)
            override = overrides[index]
            if not _has_range(override):
                _apply_override(ctx, series, override, key, original_local)
                continue
            if ctx.in_window(original_local):
                ctx.skip(series.uid, _title(override),
                         _Skip(SkipReason.UNSUPPORTED_RECURRENCE, _RANGE_MESSAGE,
                               start=original_local))
        _emit_occurrence(ctx, prepared, moment, key, original_local)

    for index, override in enumerate(overrides):
        if index not in consumed:
            _process_loose_override(ctx, override, series)

    if (len(ctx.records), len(ctx.skipped)) == before:
        last_day = (ctx.window_end - timedelta(days=1)).date()
        ctx.skipped.append(SkippedItem(
            uid=series.uid, title=prepared.title, start=None, reason=SkipReason.OUTSIDE_WINDOW,
            message=(f"The recurring event has no occurrences between "
                     f"{ctx.window_start.date().isoformat()} and {last_day.isoformat()}."),
        ))


def _emit_occurrence(ctx: _Context, prepared: _Prepared, moment: _Moment, key: str,
                     start: datetime) -> None:
    """An occurrence without an override: window filter, then rows 11-13."""
    if not ctx.in_window(start):
        return
    try:
        end = _local(_occurrence_end(prepared, moment), ctx.upload)
        ctx.emit(key, prepared.uid, prepared.title, start, end)
    except _Skip as skip:
        if skip.start is None:
            skip.start = start
        ctx.skip(prepared.uid, prepared.title, skip)


def _occurrence_end(prepared: _Prepared, moment: _Moment) -> _Moment:
    """The occurrence's end from the series' length (Design 5.4, step 3).

    ``DURATION`` series apply the duration to each occurrence (nominal days on
    the wall time, exact part on the instant). ``DTEND`` series keep the exact
    ``DTEND - DTSTART`` difference between instants, so a 1-hour class stays
    1 hour; floating series use the wall-time difference.
    """
    if prepared.duration is not None:
        return _add_duration(moment, prepared.duration)
    try:
        if moment.zone is None:
            return _Moment(moment.wall + (prepared.end.wall - prepared.start.wall), None)
        length = prepared.end.instant() - prepared.start.instant()
        return _Moment((moment.instant() + length).replace(tzinfo=None), utc_zone())
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The occurrence's times are beyond the supported dates.") from None


def _apply_override(ctx: _Context, series: _Series, override: EventComponent, key: str,
                    original_local: datetime) -> None:
    """A matched override replaces its occurrence and keeps its key (Requirement 6.6).

    The override's own rows 1-7 apply first; a skip drops the occurrence and is
    reported when the original occurrence is in the window (Requirement 6.8).
    The override's own start decides whether the result is in the window.
    """
    title = _title(override)
    try:
        prepared = _prepare(override, series.uid, title)
    except _Skip as skip:
        if ctx.in_window(original_local):
            if skip.start is None:
                skip.start = original_local
            ctx.skip(series.uid, title, skip)
        return
    try:
        start = _local(prepared.start, ctx.upload)
        if not ctx.in_window(start):
            return
        ctx.emit(key, series.uid, title, start, _local(prepared.end, ctx.upload))
    except _Skip as skip:
        ctx.skip(series.uid, title, skip)


def _process_loose_override(ctx: _Context, override: EventComponent,
                            series: _Series | None) -> None:
    """An override that replaces no generated occurrence (Requirement 6.7).

    It is imported as its own occurrence with key ``R|<RECURRENCE-ID stamp>|<uid>``.
    ``series`` is ``None`` when no recurring master in the file has its UID; the
    ``RECURRENCE-ID`` is then read as written.

    When the original start (from ``RECURRENCE-ID``) and the override's own
    start are both known and both outside the window, the override is dropped
    silently, like any out-of-window occurrence, whatever problems it has.
    """
    uid = _uid(override)
    title = _title(override)
    key_error: _Skip | None = None
    original: _Moment | None = None
    try:
        original = _recurrence_moment(override, series)
    except _Skip as error:
        key_error = error
    original_local = _try_local(original, ctx.upload)
    known = [t for t in (original_local, _own_start_local(override, ctx.upload)) if t is not None]
    if known and not any(ctx.in_window(t) for t in known):
        return
    try:
        prepared = _prepare(override, uid, title)
        if _has_range(override):
            raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE, _RANGE_MESSAGE)
        if key_error is not None:
            raise key_error
        assert original is not None
        key = _occurrence_key(original, prepared.uid)
        start = _local(prepared.start, ctx.upload)
        if not ctx.in_window(start):
            return
        ctx.emit(key, prepared.uid, title, start, _local(prepared.end, ctx.upload))
    except _Skip as skip:
        if skip.start is None:
            skip.start = original_local
        ctx.skip(uid, title, skip)


# --- Rule and date properties ------------------------------------------------


def _rule(event: EventComponent) -> RuleSpec:
    """The single supported ``RRULE`` (Design 5.2)."""
    rules = event.get_all("RRULE")
    if len(rules) > 1:
        raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE,
                    "The event has more than one RRULE, which is not supported.")
    if event.get("EXRULE") is not None:
        raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE, "EXRULE is not supported.")
    try:
        return parse_rrule(rules[0].value)
    except UnsupportedRuleError as error:
        raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE,
                    f"The recurrence rule is not supported: {error}") from None
    except ValueParseError as error:
        raise _Skip(SkipReason.MALFORMED_EVENT, f"RRULE could not be read: {error}") from None


def _until(rule: RuleSpec, zone: ZoneInfo | None) -> datetime | None:
    """``UNTIL`` in source wall time (Design 5.4).

    A ``Z`` value on a zoned series is converted to the source zone; a
    floating value is read in the source zone; a DATE is inclusive through the
    end of that day. A ``Z`` value on a floating series is malformed.
    """
    until = rule.until
    if until is None:
        return None
    if isinstance(until, DateTimeValue):
        if not until.utc:
            return until.wall
        if zone is None:
            raise _Skip(SkipReason.MALFORMED_EVENT,
                        "UNTIL has a time zone, but the series is floating.")
        try:
            converted = until.wall.replace(tzinfo=timezone.utc).astimezone(zone)
        except OverflowError:
            raise _Skip(SkipReason.MALFORMED_EVENT,
                        "UNTIL is beyond the supported dates.") from None
        return converted.replace(tzinfo=None, fold=0)
    return datetime.combine(until, time.max)


def _rdates(event: EventComponent, zone: ZoneInfo | None) -> tuple[datetime, ...]:
    props = event.get_all("RDATE")
    for prop in props:
        value_type = prop.param("VALUE")
        if value_type is not None and value_type.strip().upper() == "PERIOD":
            raise _Skip(SkipReason.UNSUPPORTED_RECURRENCE,
                        "RDATE with VALUE=PERIOD is not supported.")
    found: list[datetime] = []
    for prop in props:
        for item in _date_list(prop):
            if not isinstance(item, DateTimeValue):
                raise _Skip(SkipReason.MALFORMED_EVENT,
                            "RDATE is a date, but DTSTART is a date-time.")
            found.append(_series_wall(_moment(prop, item), zone, "RDATE"))
    return tuple(found)


def _exdates(event: EventComponent, zone: ZoneInfo | None) -> tuple[date, ...]:
    """``EXDATE`` values: source wall times, or plain dates that remove a whole day."""
    found: list[date] = []
    for prop in event.get_all("EXDATE"):
        for item in _date_list(prop):
            if isinstance(item, DateTimeValue):
                found.append(_series_wall(_moment(prop, item), zone, "EXDATE"))
            else:
                found.append(item)
    return tuple(found)


def _date_list(prop: ContentProperty) -> tuple[date | DateTimeValue, ...]:
    try:
        return parse_date_or_date_time_list(prop.value, prop.param("VALUE"))
    except ValueParseError as error:
        raise _Skip(SkipReason.MALFORMED_EVENT, f"{prop.name} could not be read: {error}") from None


def _series_wall(moment: _Moment, zone: ZoneInfo | None, name: str) -> datetime:
    """A date value in the series' source wall time.

    Floating values are read in the source zone. A value in the series' own
    zone keeps its wall time unchanged, so it still matches an occurrence that
    falls in a DST gap. Other zoned values are converted through their instant.
    """
    if moment.zone is None:
        return moment.wall
    if zone is None:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    f"{name} has a time zone, but the series is floating.")
    if moment.zone.key == zone.key:
        return moment.wall
    try:
        return moment.instant().astimezone(zone).replace(tzinfo=None, fold=0)
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    f"{name} is beyond the supported dates.") from None


# --- Overrides and keys ------------------------------------------------------


def _has_range(override: EventComponent) -> bool:
    """Whether the override's ``RECURRENCE-ID`` has a ``RANGE`` (``THISANDFUTURE``)."""
    prop = override.get("RECURRENCE-ID")
    return prop is not None and prop.param("RANGE") is not None


def _recurrence_moment(override: EventComponent, series: _Series | None) -> _Moment:
    """The original start an override replaces, from its ``RECURRENCE-ID``.

    In a zoned series a floating ``RECURRENCE-ID`` is read in the series' zone;
    in a floating series a zoned one is malformed. Without a series it is read
    as written.
    """
    props = override.get_all("RECURRENCE-ID")
    if len(props) != 1:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The override must have exactly one RECURRENCE-ID.")
    prop = props[0]
    value = _parse_date_property(prop)
    if not isinstance(value, DateTimeValue):
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "RECURRENCE-ID is a date; only date-time occurrences can be imported.")
    tzid = prop.param("TZID")
    if tzid is not None and not value.utc and resolve_tzid(tzid) is None:
        raise _Skip(SkipReason.UNKNOWN_TIMEZONE, f"Time zone '{tzid}' is not recognized.")
    moment = _moment(prop, value)
    if series is not None:
        if series.zone is None and moment.zone is not None:
            raise _Skip(SkipReason.MALFORMED_EVENT,
                        "RECURRENCE-ID has a time zone, but the series is floating.")
        if series.zone is not None and moment.zone is None:
            moment = _Moment(moment.wall, series.zone)
    return moment


def _occurrence_key(original: _Moment, uid: str) -> str:
    """``R|<stamp>|<uid>``: UTC instant for zoned, wall time for floating (Design 2)."""
    if original.zone is None:
        return f"R|{_stamp(original.wall)}|{uid}"
    try:
        instant = original.instant()
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The occurrence's times are beyond the supported dates.") from None
    return f"R|{_stamp(instant)}Z|{uid}"


def _stamp(value: datetime) -> str:
    """``YYYYMMDDTHHMMSS``, zero-padded whatever the platform's ``strftime`` does."""
    return (f"{value.year:04d}{value.month:02d}{value.day:02d}"
            f"T{value.hour:02d}{value.minute:02d}{value.second:02d}")


def _own_start_local(event: EventComponent, upload: ZoneInfo) -> datetime | None:
    """The event's upload-local ``DTSTART`` when it can be read, else ``None``."""
    starts = event.get_all("DTSTART")
    if len(starts) != 1:
        return None
    prop = starts[0]
    try:
        value = parse_date_or_date_time(prop.value, prop.param("VALUE"))
    except ValueParseError:
        return None
    if not isinstance(value, DateTimeValue):
        return None
    tzid = prop.param("TZID")
    if tzid is not None and not value.utc and resolve_tzid(tzid) is None:
        return None
    return _try_local(_moment(prop, value), upload)


def _try_local(moment: _Moment | None, upload: ZoneInfo) -> datetime | None:
    if moment is None:
        return None
    try:
        return _local(moment, upload)
    except _Skip:
        return None


# --- Expansion bounds --------------------------------------------------------


def _local_to_source_wall(local: datetime, upload: ZoneInfo, zone: ZoneInfo | None) -> datetime:
    """A naive upload-local time (resolved with ``fold=0``) as source wall time."""
    if zone is None:
        return local
    try:
        aware = local.replace(tzinfo=upload, fold=0)
        return aware.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None, fold=0)
    except OverflowError:
        return datetime.max if local.year > 5000 else datetime.min


def _shift(value: datetime, delta: timedelta) -> datetime:
    """``value + delta``, clamped to the representable range."""
    try:
        return value + delta
    except OverflowError:
        return datetime.max if delta > timedelta(0) else datetime.min


# ---------------------------------------------------------------------------
# Rows 1-7
# ---------------------------------------------------------------------------


def _prepare(event: EventComponent, uid: str | None, title: str) -> _Prepared:
    """Run rows 1-7; raise ``_Skip`` at the first failing row."""
    if event.malformed:  # row 1
        raise _Skip(SkipReason.MALFORMED_EVENT, "The event contains a line that could not be read.")
    if uid is None:  # row 2
        raise _Skip(SkipReason.MISSING_UID)
    status = event.get("STATUS")  # row 3
    if status is not None and status.value.strip().upper() == "CANCELLED":
        raise _Skip(SkipReason.CANCELLED)

    starts = event.get_all("DTSTART")  # row 4
    if not starts:
        raise _Skip(SkipReason.MISSING_START)
    if len(starts) > 1:
        raise _Skip(SkipReason.MALFORMED_EVENT, "The event has more than one DTSTART.")
    start_value = _parse_date_property(starts[0])
    if not isinstance(start_value, DateTimeValue):  # row 5
        raise _Skip(SkipReason.ALL_DAY)

    _check_zones(event)  # row 6
    start = _moment(starts[0], start_value)

    end, duration = _end(event, start)  # row 7
    if not _before(start, end):
        raise _Skip(SkipReason.INVALID_INTERVAL)
    return _Prepared(event=event, uid=uid, title=title, start=start, end=end, duration=duration)


def _check_zones(event: EventComponent) -> None:
    for name in _ZONED_PROPERTIES:
        for prop in event.get_all(name):
            tzid = prop.param("TZID")
            if tzid is not None and resolve_tzid(tzid) is None:
                raise _Skip(SkipReason.UNKNOWN_TIMEZONE, f"Time zone '{tzid}' is not recognized.")


def _end(event: EventComponent, start: _Moment) -> tuple[_Moment, DurationValue | None]:
    """The end from ``DTEND``, or ``DTSTART + DURATION``, or ``DTSTART`` itself."""
    ends = event.get_all("DTEND")
    durations = event.get_all("DURATION")
    if len(ends) + len(durations) > 1:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The event must have at most one DTEND or DURATION.")
    if ends:
        value = _parse_date_property(ends[0])
        if not isinstance(value, DateTimeValue):
            raise _Skip(SkipReason.MALFORMED_EVENT,
                        "DTEND is a date, but DTSTART is a date-time.")
        end = _moment(ends[0], value)
        if (end.zone is None) != (start.zone is None):
            raise _Skip(SkipReason.MALFORMED_EVENT,
                        "DTSTART and DTEND must both be floating or both have a time zone.")
        return end, None
    if durations:
        try:
            duration = parse_duration(durations[0].value)
        except ValueParseError as error:
            raise _Skip(SkipReason.MALFORMED_EVENT, f"DURATION could not be read: {error}") from None
        return _add_duration(start, duration), duration
    # No DTEND or DURATION: zero length (RFC 5545), which row 7 rejects.
    return start, None


def _add_duration(start: _Moment, duration: DurationValue) -> _Moment:
    """Apply ``duration`` in the start's source zone (Requirement 3.12; Design 4.4).

    The nominal days are added to the wall time, the result is resolved with
    ``fold=0``, and the exact part is added to that instant. A zoned result is
    returned as a UTC wall time in ``Etc/UTC``.
    """
    try:
        nominal = start.wall + timedelta(days=duration.nominal_days)
        if start.zone is None:
            return _Moment(nominal + duration.exact, None)
        instant = _instant(nominal, start.zone) + duration.exact
        return _Moment(instant.replace(tzinfo=None), utc_zone())
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The event's DURATION goes beyond the supported dates.") from None


def _before(start: _Moment, end: _Moment) -> bool:
    """``start < end``: instants for zoned times, wall times for floating ones."""
    if start.zone is None:
        return start.wall < end.wall
    try:
        return start.instant() < end.instant()
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The event's times are beyond the supported dates.") from None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _uid(event: EventComponent) -> str | None:
    prop = event.get("UID")
    if prop is None:
        return None
    return unescape_text(prop.value).strip() or None


def _title(event: EventComponent) -> str:
    """Decoded, trimmed ``SUMMARY``; ``Untitled event`` if blank; at most 200 characters."""
    prop = event.get("SUMMARY")
    text = unescape_text(prop.value).strip() if prop is not None else ""
    if not text:
        return UNTITLED
    if len(text) > TITLE_MAX:
        text = text[:TITLE_MAX].strip()
    return text


def _parse_date_property(prop: ContentProperty):
    try:
        return parse_date_or_date_time(prop.value, prop.param("VALUE"))
    except ValueParseError as error:
        raise _Skip(SkipReason.MALFORMED_EVENT, f"{prop.name} could not be read: {error}") from None


def _moment(prop: ContentProperty, value: DateTimeValue) -> _Moment:
    """Attach the source zone: UTC for ``Z``, the ``TZID`` zone, or floating."""
    if value.utc:
        return _Moment(value.wall, utc_zone())
    tzid = prop.param("TZID")
    if tzid is None:
        return _Moment(value.wall, None)
    # Row 6 already checked that every TZID resolves.
    return _Moment(value.wall, resolve_tzid(tzid))


def _instant(wall: datetime, zone: ZoneInfo) -> datetime:
    return wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)


def _local(moment: _Moment, upload: ZoneInfo) -> datetime:
    """Row 9: naive local time in the upload zone."""
    try:
        return to_local(moment.wall, moment.zone, upload)
    except OverflowError:
        raise _Skip(SkipReason.MALFORMED_EVENT,
                    "The event's times are beyond the supported dates.") from None
