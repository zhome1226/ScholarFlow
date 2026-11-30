from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from .models import digest


class BudgetExceeded(RuntimeError):
    pass


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class Store:
    """Business artifacts and request reservations; separate from graph checkpoints."""

    def __init__(self, run_dir: Path, signature: dict):
        self.root = run_dir.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "raw").mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / "registry.sqlite")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, kind TEXT NOT NULL, cache_key TEXT,
                status TEXT NOT NULL, artifact TEXT, created_at TEXT NOT NULL);
        """)
        expected = digest(signature)
        previous = self.get("run_signature")
        if previous and previous != expected:
            self.db.close()
            raise ValueError("Run configuration changed; use a new run_id")
        self.put("run_signature", expected)
        self.put("manifest", signature)

    def close(self):
        self.db.close()

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT payload FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value):
        with self.db:
            self.db.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                            (key, json.dumps(value, ensure_ascii=False)))

    def reserve(self, kind: str, maximum: int, cache_key: str = "") -> str:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            used = self.db.execute("SELECT COUNT(*) FROM requests WHERE kind=?", (kind,)).fetchone()[0]
            if used >= maximum:
                raise BudgetExceeded(kind)
            request_id = uuid.uuid4().hex
            self.db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?)",
                            (request_id, kind, cache_key, "reserved", None, utcnow()))
        return request_id

    def finish(self, request_id: str, status: str, artifact: str | None = None):
        with self.db:
            self.db.execute("UPDATE requests SET status=?,artifact=COALESCE(?,artifact) WHERE id=?", (status, artifact, request_id))

    def count(self, kind: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM requests WHERE kind=?", (kind,)).fetchone()[0]

    def event(self, stage: str, payload: dict):
        self.put("event." + utcnow() + "." + uuid.uuid4().hex, {"time": utcnow(), "stage": stage, **payload})

    def events(self):
        return [json.loads(r[0]) for r in self.db.execute("SELECT payload FROM kv WHERE key LIKE 'event.%' ORDER BY key")]

    def cached_http(self, key: str) -> str | None:
        row = self.db.execute("SELECT artifact FROM requests WHERE kind='http' AND cache_key=? AND status='ok' ORDER BY created_at LIMIT 1", (key,)).fetchone()
        return row[0] if row else None

    def archive(self, data: bytes, suffix: str) -> str:
        from hashlib import sha256
        name = f"raw/{sha256(data).hexdigest()}.{suffix}"
        path = self.root / name
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(data)
        elif path.read_bytes() != data:
            raise ValueError("Existing content-addressed artifact is corrupt; not overwritten")
        return name

    def read_artifact(self, name: str) -> bytes:
        candidate = (self.root / name).resolve()
        if not candidate.is_relative_to(self.root / "raw"):
            raise ValueError("Artifact outside raw directory")
        from hashlib import sha256
        data = candidate.read_bytes()
        if sha256(data).hexdigest() != candidate.name.split(".", 1)[0]:
            raise ValueError("Raw artifact integrity check failed")
        return data

    @contextmanager
    def lock(self):
        """OS-released lock: one process per run, no stale lock deletion."""
        import os
        lock_path = self.root / "run.lock"
        with lock_path.open("a+b") as stream:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                if lock_path.stat().st_size == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
