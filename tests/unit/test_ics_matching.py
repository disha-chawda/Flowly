"""Unit tests for ``plan_import`` in ``app.ics.matching`` (Design 6.1).

Pure: records and stored rows are built directly from datetimes, no database.

Validates: Requirements 5.5, 5.6, 5.7, 5.8, 12.5
"""

from datetime import datetime

from app.ics.matching import ImportPlan, StoredImport, plan_import
from app.ics.types import ImportRecord, SkipReason


def record(key: str, title: str = "Meeting", start=datetime(2026, 1, 1, 9, 0),
           end=datetime(2026, 1, 1, 10, 0)) -> ImportRecord:
    return ImportRecord(import_key=key, uid=f"uid-{key}", title=title, start=start, end=end)


def stored(key: str, id: int, title: str = "Meeting", start=datetime(2026, 1, 1, 9, 0),
           end=datetime(2026, 1, 1, 10, 0)) -> StoredImport:
    return StoredImport(id=id, import_key=key, title=title, start=start, end=end)


def test_create_when_key_is_new():
    rec = record("S|a")
    plan = plan_import([rec], {})
    assert plan.creates == (rec,)
    assert plan.updates == ()
    assert plan.unchanged == ()


def test_unchanged_when_title_start_end_all_equal():
    rec = record("S|a")
    plan = plan_import([rec], {"S|a": stored("S|a", id=7)})
    assert plan.creates == ()
    assert plan.updates == ()
    assert len(plan.unchanged) == 1
    item = plan.unchanged[0]
    assert item.reason is SkipReason.UNCHANGED
    assert item.message == "Already up to date."
    assert item.uid == rec.uid
    assert item.title == rec.title
    assert item.start == rec.start
    assert item.count == 1


def test_update_when_title_differs():
    rec = record("S|a", title="New title")
    plan = plan_import([rec], {"S|a": stored("S|a", id=3, title="Old title")})
    assert plan.creates == ()
    assert plan.unchanged == ()
    assert plan.updates == ((3, rec),)


def test_update_when_only_start_differs():
    rec = record("S|a", start=datetime(2026, 1, 1, 8, 0))
    plan = plan_import([rec], {"S|a": stored("S|a", id=5)})
    assert plan.updates == ((5, rec),)
    assert plan.creates == ()
    assert plan.unchanged == ()


def test_update_when_only_end_differs():
    rec = record("S|a", end=datetime(2026, 1, 1, 11, 0))
    plan = plan_import([rec], {"S|a": stored("S|a", id=9)})
    assert plan.updates == ((9, rec),)
    assert plan.creates == ()
    assert plan.unchanged == ()


def test_record_order_is_kept_across_outcomes():
    # Interleave the three outcomes so a stable order is meaningful.
    r_new1 = record("S|new1")
    r_same1 = record("S|same1")
    r_upd1 = record("S|upd1", title="Changed 1")
    r_new2 = record("S|new2")
    r_upd2 = record("S|upd2", end=datetime(2026, 1, 1, 12, 0))
    r_same2 = record("S|same2")
    records = [r_new1, r_same1, r_upd1, r_new2, r_upd2, r_same2]
    existing = {
        "S|same1": stored("S|same1", id=1),
        "S|upd1": stored("S|upd1", id=2, title="Original 1"),
        "S|upd2": stored("S|upd2", id=3),
        "S|same2": stored("S|same2", id=4),
    }

    plan = plan_import(records, existing)

    assert plan.creates == (r_new1, r_new2)
    assert plan.updates == ((2, r_upd1), (3, r_upd2))
    assert [item.uid for item in plan.unchanged] == [r_same1.uid, r_same2.uid]


def test_returns_import_plan_instance():
    assert isinstance(plan_import([], {}), ImportPlan)
