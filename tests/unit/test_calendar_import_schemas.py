"""Unit tests for the calendar-import response schemas.

Validates: Requirement 10.5; Design 3.3
"""

from app.ics.types import SkipReason
from app.schemas.calender_import import SkippedItemRead


def test_past_event_aggregate_serializes_as_in_design_example():
    """A past_event item with null fields matches the Design 3.3 JSON example."""
    item = SkippedItemRead(
        uid=None,
        title=None,
        start_time=None,
        reason=SkipReason.PAST_EVENT,
        message="312 events ended before 2026-10-27 00:00 and were not imported.",
        count=312,
    )

    assert item.model_dump(mode="json") == {
        "uid": None,
        "title": None,
        "start_time": None,
        "reason": "past_event",
        "message": "312 events ended before 2026-10-27 00:00 and were not imported.",
        "count": 312,
    }
