"""Unit tests for ``CommitmentRepository.get_by_import_keys`` and ``apply_import``.

Runs against a fresh in-memory SQLite database per test; ``flowly.db`` is never
touched.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.data.commitment_repository import CommitmentRepository
from app.data.database import Base
from app.data.models import Commitment
from app.domain.enums import Source


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _commitment(n: int, **kwargs) -> Commitment:
    start = datetime(2026, 1, 5, 9, 0) + timedelta(hours=n)
    return Commitment(
        title=f"commitment-{n}",
        start_time=start,
        end_time=start + timedelta(minutes=30),
        **kwargs,
    )


def test_get_by_import_keys_handles_more_than_500_keys(session):
    """Lookup is chunked at 500 keys; every match across chunks is returned."""
    total = 1203
    session.add_all(
        [
            _commitment(n, source=Source.ICS_IMPORT, import_key=f"S|{n}@example.com")
            for n in range(total)
        ]
    )
    session.commit()

    keys = [f"S|{n}@example.com" for n in range(total)]
    keys.append("S|missing@example.com")  # absent keys are simply not returned

    found = CommitmentRepository(session).get_by_import_keys(keys)

    assert len(found) == total
    assert {c.import_key for c in found} == set(keys[:total])


def test_get_by_import_keys_never_returns_manual_rows(session):
    """Manual rows have a NULL import_key and must not match any lookup."""
    session.add_all(
        [
            _commitment(0),
            _commitment(1),
            _commitment(2, source=Source.ICS_IMPORT, import_key="S|a@example.com"),
        ]
    )
    session.commit()

    repo = CommitmentRepository(session)
    found = repo.get_by_import_keys(["S|a@example.com", None, ""])

    assert [c.import_key for c in found] == ["S|a@example.com"]
    assert all(c.source != Source.MANUAL for c in found)
    assert repo.get_by_import_keys([]) == []


def test_apply_import_duplicate_import_key_in_new_leaves_table_unchanged(session):
    """A unique violation inside ``new`` rolls back the whole import."""
    existing = _commitment(0, source=Source.ICS_IMPORT, import_key="S|existing@example.com")
    session.add(existing)
    session.commit()

    new = [
        _commitment(1, source=Source.ICS_IMPORT, import_key="S|dup@example.com"),
        _commitment(2, source=Source.ICS_IMPORT, import_key="S|dup@example.com"),
    ]

    with pytest.raises(Exception):
        CommitmentRepository(session).apply_import(new, [])

    rows = session.query(Commitment).all()
    assert len(rows) == 1
    assert rows[0].import_key == "S|existing@example.com"
    assert rows[0].title == "commitment-0"


def test_apply_import_update_keeps_id_created_at_and_source(session):
    """Updating a row from an import must not change its identity or provenance."""
    original = _commitment(0, source=Source.ICS_IMPORT, import_key="S|a@example.com")
    session.add(original)
    session.commit()
    session.refresh(original)
    original_id = original.id
    original_created_at = original.created_at

    new_start = datetime(2026, 2, 1, 14, 0)
    changed = Commitment(
        id=original_id,
        title="renamed",
        start_time=new_start,
        end_time=new_start + timedelta(hours=1),
        import_key="S|a@example.com",
    )

    CommitmentRepository(session).apply_import([], [changed])

    session.expire_all()
    rows = session.query(Commitment).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.id == original_id
    assert row.created_at == original_created_at
    assert row.source == Source.ICS_IMPORT
    assert row.title == "renamed"
    assert row.start_time == new_start
    assert row.end_time == new_start + timedelta(hours=1)
