"""Local pilot: one ZCode worker, SQLite queue, attempt-bound PDF receipts."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
import time
from urllib.parse import quote

PLUGIN_DIR = Path(__file__).resolve().parent
SKILLS = PLUGIN_DIR / "skills"
if not (SKILLS / "scholarflow-pdf-fetcher" / "SKILL.md").is_file():
    SKILLS = PLUGIN_DIR.parents[1] / ".zcode" / "skills"
SCRIPTS = SKILLS / "scholarflow-pdf-fetcher" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from mcp_stdio import BridgeError, REASONS, serve
from receipt import MAX_BYTES, check_pdf
from publisher_api import classify_doi, fetch_via_official_api, get_masked_key_status, normalize_doi


QUEUE_TTL = 30 * 60
ATTEMPT_TTL = 8 * 60
ACTIVE = ("queued", "claimed", "paused", "needs_reconcile", "verified", "cancelled_unconfirmed")
PUBLIC = "job_id, doi, title, status, reason, created, updated, deadline, pages, bytes, sha256"


def require_plain(path: Path, kind: str):
    info = path.lstat()
    check = stat.S_ISDIR if kind == "dir" else stat.S_ISREG
    if not check(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise BridgeError("unexpected_delivery_path")
    if kind == "file" and info.st_nlink != 1:
        raise BridgeError("unexpected_delivery_path")
    return info


class Queue:
    def __init__(self, root: Path):
        if not root.is_absolute():
            raise BridgeError("state_dir_must_be_absolute")
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        require_plain(root, "dir")
        self.inbox = self.root / "inbox"
        self.inbox.mkdir(exist_ok=True)
        require_plain(self.inbox, "dir")
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, doi TEXT NOT NULL, title TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT, created REAL NOT NULL,
                updated REAL NOT NULL, deadline REAL NOT NULL, attempt TEXT UNIQUE,
                pages INTEGER, bytes INTEGER, sha256 TEXT, pdf BLOB
            )""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.root / "queue.sqlite3", timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _public(db, job_id):
        row = db.execute(f"SELECT {PUBLIC} FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise BridgeError("job_not_found")
        return dict(row)

    @staticmethod
    def _expire(db, now):
        db.execute("""UPDATE jobs SET status='expired', reason='queue_timeout', updated=?
                      WHERE status='queued' AND deadline<=?""", (now, now))
        db.execute("""UPDATE jobs SET status='needs_reconcile', reason='attempt_timeout', updated=?
                      WHERE status IN ('claimed', 'paused') AND deadline<=?""", (now, now))

    def enqueue(self, doi: str, title: str) -> dict:
        try:
            doi = normalize_doi(doi)
        except ValueError:
            raise BridgeError("invalid_doi") from None
        title = " ".join(title.split())
        if not 5 <= len(title) <= 500 or any(ord(c) < 32 for c in title):
            raise BridgeError("invalid_title")
        with self.transaction() as db:
            now = time.time()
            self._expire(db, now)
            existing = db.execute("SELECT job_id FROM jobs WHERE doi=? AND status IN (?,?,?,?,?,?)",
                                  (doi, *ACTIVE)).fetchone()
            if existing:
                return {**self._public(db, existing[0]), "reused": True}
            job_id = secrets.token_hex(16)
            db.execute("""INSERT INTO jobs(job_id,doi,title,status,created,updated,deadline)
                          VALUES (?,?,?,'queued',?,?,?)""", (job_id, doi, title, now, now, now + QUEUE_TTL))
            return {**self._public(db, job_id), "reused": False}

    def list_jobs(self, limit: int = 50) -> list[dict]:
        with self.transaction() as db:
            self._expire(db, time.time())
            rows = db.execute(f"SELECT {PUBLIC} FROM jobs ORDER BY created DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
            return [dict(r) for r in rows]

    def status(self, job_id: str) -> dict:
        with self.transaction() as db:
            self._expire(db, time.time())
            return self._public(db, job_id)

    def cancel(self, job_id: str) -> dict:
        with self.transaction() as db:
            status = self._public(db, job_id)["status"]
            if status == "queued":
                db.execute("UPDATE jobs SET status='cancelled',reason=NULL,updated=? WHERE job_id=?", (time.time(), job_id))
            elif status in ("claimed", "paused", "needs_reconcile"):
                db.execute("UPDATE jobs SET status='cancelled_unconfirmed',reason='confirm_worker_stopped',updated=? WHERE job_id=?",
                           (time.time(), job_id))
            return self._public(db, job_id)

    def confirm_stopped(self, job_id: str) -> dict:
        with self.transaction() as db:
            if self._public(db, job_id)["status"] != "cancelled_unconfirmed":
                raise BridgeError("cancel_first_and_confirm_worker_stopped")
            db.execute("UPDATE jobs SET status='cancelled',reason=NULL,updated=? WHERE job_id=?", (time.time(), job_id))
            return self._public(db, job_id)

    def claim(self) -> dict:
        with self.transaction() as db:
            now = time.time()
            self._expire(db, now)
            if db.execute("SELECT 1 FROM jobs WHERE status IN ('claimed','paused','needs_reconcile','cancelled_unconfirmed')").fetchone():
                return {"status": "busy_or_reconcile"}
            row = db.execute("SELECT job_id FROM jobs WHERE status='queued' ORDER BY created,job_id LIMIT 1").fetchone()
            if row is None:
                return {"status": "queue_empty"}
            job_id, attempt = row[0], secrets.token_hex(24)
            require_plain(self.inbox, "dir")
            (self.inbox / attempt).mkdir()
            db.execute("""UPDATE jobs SET status='claimed',attempt=?,updated=?,deadline=? WHERE job_id=?""",
                       (attempt, now, now + ATTEMPT_TTL, job_id))
            job = self._public(db, job_id)
        pub_info = classify_doi(job["doi"])
        fast_script_path = (
            str(SCRIPTS / "iab_pdf_autosave.mjs")
            if pub_info["fast_script"] == "sciencedirect_iab" else None
        )
        api_keys_configured = any(item["configured"] for item in get_masked_key_status(self.root))
        return {**job, "attempt_id": attempt,
                "publisher": pub_info["publisher"],
                "fast_script": pub_info["fast_script"],
                "fast_script_path": fast_script_path,
                "api_keys_configured": api_keys_configured,
                "official_entry": "https://doi.org/" + quote(job["doi"], safe="/"),
                "allowed_article_hosts": pub_info["allowed_article_hosts"],
                "delivery_path": str(self.inbox / attempt / "delivery.pdf"), "max_pdf_bytes": MAX_BYTES}

    def wait_for_job(self, timeout_seconds: int = 120, poll_interval: float = 1.0) -> dict:
        """Long-poll SQLite locally with zero LLM calls until a queued job arrives or timeout."""
        timeout = max(1, min(int(timeout_seconds), 300))
        interval = max(0.05, min(float(poll_interval), 2.0))
        started = time.monotonic()
        deadline = started + timeout
        while True:
            result = self.claim()
            if result.get("status") != "queue_empty":
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "wait_timeout", "waited_seconds": round(time.monotonic() - started, 1)}
            time.sleep(min(interval, remaining))

    def try_api(self, job_id: str, attempt: str, *, opener=None) -> dict:
        """Attempt zero-browser legal OA / configured publisher API fetch into this attempt's delivery_path."""
        with self.transaction() as db:
            row = self._attempt(db, job_id, attempt, ("claimed", "paused"))
        delivery = self.inbox / attempt / "delivery.pdf"
        outcome = fetch_via_official_api(row["doi"], delivery, state_dir=self.root, opener=opener)
        if not outcome.get("fetched"):
            return {"api_fetched": False, "publisher": outcome.get("publisher"), "reason": outcome.get("reason"),
                    "tried": outcome.get("tried", [])}
        verified = self.receive(job_id, attempt)
        return {"api_fetched": True, "route": outcome.get("route"), "job": verified}

    def _attempt(self, db, job_id, attempt, states):
        now = time.time()
        row = db.execute("SELECT doi,title,attempt,status,deadline FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if (not row or not row["attempt"] or not secrets.compare_digest(row["attempt"], attempt)
                or row["status"] not in states or (row["status"] != "verified" and now >= row["deadline"])):
            raise BridgeError("inactive_or_stale_attempt")
        return row

    def report(self, job_id, attempt, reason):
        if reason not in REASONS:
            raise BridgeError("unknown_reason_code")
        with self.transaction() as db:
            self._attempt(db, job_id, attempt, ("claimed", "paused"))
            db.execute("UPDATE jobs SET status='paused',reason=?,updated=? WHERE job_id=?",
                       (reason, time.time(), job_id))
            return self._public(db, job_id)

    def receive(self, job_id, attempt):
        with self.transaction() as db:
            row = self._attempt(db, job_id, attempt, ("claimed", "paused", "verified"))
            if row["status"] == "verified":
                return self._public(db, job_id)
        # Read only this attempt's designated file; the Agent never supplies a path.
        delivery = self.inbox / attempt / "delivery.pdf"
        try:
            require_plain(self.root, "dir")
            require_plain(self.inbox, "dir")
            require_plain(delivery.parent, "dir")
            before = require_plain(delivery, "file")
            if before.st_size > MAX_BYTES:
                proof, data = {"status": "invalid_pdf", "reason": "too_large"}, None
            else:
                with delivery.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not os.path.samestat(before, opened):
                        raise BridgeError("unexpected_delivery_path")
                    data = stream.read(MAX_BYTES + 1)
                    after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(data) != after.st_size:
                    raise BridgeError("delivery_not_stable")
                proof = check_pdf(data, row["doi"], row["title"])
        except FileNotFoundError:
            raise BridgeError("delivery_not_found") from None
        with self.transaction() as db:
            current = self._attempt(db, job_id, attempt, ("claimed", "paused", "verified"))
            if current["status"] != "verified":
                db.execute("""UPDATE jobs SET status=?,reason=?,updated=?,pages=?,bytes=?,sha256=?,pdf=?
                              WHERE job_id=?""", (proof["status"], proof.get("reason"), time.time(),
                                                 proof.get("pages"), proof.get("bytes"), proof.get("sha256"),
                                                 data if proof["status"] == "verified" else None, job_id))
            return self._public(db, job_id)

    def export(self, job_id, destination: Path):
        with self.transaction() as db:
            public = self._public(db, job_id)
            if public["status"] != "verified":
                raise BridgeError("no_verified_pdf")
            pdf = db.execute("SELECT pdf FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        with destination.open("xb") as stream:
            stream.write(pdf)
        return public


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, default=os.environ.get("SCHOLARFLOW_BRIDGE_STATE")
                        or Path.home() / ".scholarflow" / "zcode-pdf" / "state")
    sub = parser.add_subparsers(dest="operation", required=True)
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("doi")
    enqueue.add_argument("title")
    sub.add_parser("mcp")
    sub.add_parser("list")
    sub.add_parser("keys")
    try_api_cmd = sub.add_parser("try-api")
    try_api_cmd.add_argument("job_id")
    try_api_cmd.add_argument("attempt_id")
    for operation in ("status", "cancel", "confirm_stopped", "export"):
        action = sub.add_parser(operation)
        action.add_argument("job_id")
        if operation == "export":
            action.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        queue = Queue(args.state_dir)
        if args.operation == "mcp":
            serve(queue)
            return
        if args.operation == "enqueue":
            result = queue.enqueue(args.doi, args.title)
        elif args.operation == "list":
            result = {"jobs": queue.list_jobs()}
        elif args.operation == "keys":
            result = {"keys": get_masked_key_status(args.state_dir)}
        elif args.operation == "try-api":
            result = queue.try_api(args.job_id, args.attempt_id)
        elif args.operation == "export":
            result = queue.export(args.job_id, args.destination)
        else:
            result = getattr(queue, args.operation)(args.job_id)
        print(json.dumps(result, ensure_ascii=True))
    except (BridgeError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, BridgeError) else type(exc).__name__}), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
