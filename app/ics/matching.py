"""Match normalized records against stored imports (Design 6.1).

``plan_import`` compares the records produced by ``normalize_events`` with the
rows already stored under each ``import_key`` and splits them into three
outcomes, keeping file order (Requirement 5.5-5.8):

- a record whose key is not stored is a create;
- a record whose stored row has the same title, start, and end is unchanged
  (reported as a ``SkippedItem`` with ``SkipReason.UNCHANGED``);
- a record whose stored row differs in any of title, start, or end is an
  update, paired with the stored row's id.

Manual rows never take part, because their ``import_key`` is ``NULL`` and so
they never appear in ``stored`` (Requirement 12.5).

Standard library and ``app.ics.types`` only (Requirement 12.1).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.ics.types import ImportRecord, SkippedItem, SkipReason

_UNCHANGED_MESSAGE = "Already up to date."


@dataclass(frozen=True)
class StoredImport:
    """One existing imported commitment, keyed by its ``import_key`` (Design 6.1)."""

    id: int
    import_key: str
    title: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ImportPlan:
    """The three outcomes of matching, each in file order (Design 6.1)."""

    creates: tuple[ImportRecord, ...]
    updates: tuple[tuple[int, ImportRecord], ...]
    unchanged: tuple[SkippedItem, ...]


def plan_import(
    records: Sequence[ImportRecord],
    stored: Mapping[str, StoredImport],
) -> ImportPlan:
    """Split ``records`` into creates, updates, and unchanged (Design 6.1).

    Every record lands in exactly one outcome, decided by its stored row (if
    any), and the original record order is preserved across all three lists.
    """
    creates: list[ImportRecord] = []
    updates: list[tuple[int, ImportRecord]] = []
    unchanged: list[SkippedItem] = []
    for record in records:
        existing = stored.get(record.import_key)
        if existing is None:
            creates.append(record)
        elif (existing.title == record.title
              and existing.start == record.start
              and existing.end == record.end):
            unchanged.append(SkippedItem(
                uid=record.uid,
                title=record.title,
                start=record.start,
                reason=SkipReason.UNCHANGED,
                message=_UNCHANGED_MESSAGE,
            ))
        else:
            updates.append((existing.id, record))
    return ImportPlan(
        creates=tuple(creates),
        updates=tuple(updates),
        unchanged=tuple(unchanged),
    )
