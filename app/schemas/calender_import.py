# Response schemas for calender import: skipped items and the import summary (Design: 3.3)

from pydantic import BaseModel
from datetime import datetime
from app.ics.types import SkipReason

class SkippedItemRead(BaseModel):
    uid: str | None
    title: str | None
    start_time: datetime | None      # naive local time in the upload zone
    reason: SkipReason               # str enum from app.ics.types
    message: str
    count: int  = 1

class ImportSummary(BaseModel):
    timezone: str
    created: int
    updated: int
    skipped: int                     # == sum(item.count for item in skipped_items)
    skipped_items: list[SkippedItemRead]