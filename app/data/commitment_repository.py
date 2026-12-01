from __future__ import annotations
from sqlalchemy.orm import Session
from app.data.models import Commitment



class CommitmentRepository:
    def __init__(self, db: Session):
        self.db = db

    def create(self, commitment: Commitment):
        self.db.add(commitment)
        self.db.commit()
        self.db.refresh(commitment)
        return commitment

    def get_by_id(self, commitment_id: int):
        return self.db.get(Commitment, commitment_id)


    def list(self):
        return self.db.query(Commitment).all()

    def update(self, commitment: Commitment):
        updated_commitment = self.db.merge(commitment)
        self.db.commit()
        self.db.refresh(updated_commitment)
        return updated_commitment

    def discard(self, commitment: Commitment):
        """Drop any pending in-memory changes to ``commitment``.

        Expires the instance so unflushed attribute mutations are forgotten and
        the next access reloads the stored values. Used to roll back a rejected
        update without committing the inverted state.
        """
        self.db.expire(commitment)

    def delete(self, commitment: Commitment):
        self.db.delete(commitment)
        self.db.commit()

    # Return commitments whose import_key is in keys, query  500 at a time
    def get_by_import_keys(self, keys: list[str]) -> list[Commitment]:
        if not keys:
            return []
        results = []
        for i in range(0, len(keys), 500):
            chunk = keys[i:i+500]
            results.extend(self.db.query(Commitment).filter(Commitment.import_key.in_(chunk)).all())
        return results

    # Add new commitments and update changed ones in one transaction; roll back on any error
    def apply_import(self, new: list[Commitment], changed: list[Commitment]) -> None:
        try:
            for commitment in new:
                self.db.add(commitment)

            for commitment in changed:
                existing = self.db.get(Commitment, commitment.id)
                existing.title = commitment.title
                existing.start_time = commitment.start_time
                existing.end_time = commitment.end_time

            self.db.commit()
        
        except Exception:
            self.db.rollback()
            raise



