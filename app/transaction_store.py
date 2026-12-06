import json
import threading
from pathlib import Path
from typing import Dict, List, Optional

from app.models import TransactionRecord, TransactionStatus


class TransactionStore:
    """Simple JSON-backed store for transaction records.

    This is intentionally lightweight for local/demo use. It keeps an in-memory
    index and persists changes to disk so failed transactions can be inspected
    and retried after restarts.
    """

    def __init__(self, file_path: str):
        self.file_path = Path(file_path)
        self._lock = threading.Lock()
        self._records: Dict[str, TransactionRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.file_path.exists():
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            self._persist_unlocked()
            return
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raw = []
        for item in raw:
            record = TransactionRecord.model_validate(item)
            self._records[record.transaction_id] = record

    def _persist_unlocked(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        data = [r.model_dump() for r in self._records.values()]
        tmp_path = self.file_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(self.file_path)

    def save(self, record: TransactionRecord) -> TransactionRecord:
        with self._lock:
            record.touch()
            self._records[record.transaction_id] = record
            self._persist_unlocked()
            return record

    def get(self, transaction_id: str) -> Optional[TransactionRecord]:
        with self._lock:
            record = self._records.get(transaction_id)
            return record.model_copy(deep=True) if record else None

    def list(self, status: Optional[TransactionStatus] = None) -> List[TransactionRecord]:
        with self._lock:
            records = list(self._records.values())
            if status is not None:
                records = [r for r in records if r.status == status]
            records.sort(key=lambda r: r.updated_at, reverse=True)
            return [r.model_copy(deep=True) for r in records]

    def list_failed(self) -> List[TransactionRecord]:
        return self.list(status=TransactionStatus.FAILED)

    def find_successful_create_by_idempotency_key(
        self, idempotency_key: str
    ) -> Optional[TransactionRecord]:
        with self._lock:
            matches = [
                r
                for r in self._records.values()
                if r.operation == "create_order"
                and r.idempotency_key == idempotency_key
                and r.status == TransactionStatus.SUCCESS
            ]
            if not matches:
                return None
            # Return most recent
            matches.sort(key=lambda r: r.updated_at, reverse=True)
            return matches[0].model_copy(deep=True)
