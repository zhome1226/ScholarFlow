"""Direct DOI/list acquisition. Each run owns its receipts; no MCP or shared queue."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote

from paper_inputs import read_papers
from paper_title import resolve_title
from publisher_api import classify_doi, fetch_via_official_api
from receipt import MAX_BYTES, check_pdf
from setup_runtime import ensure_runtime, home


FIELDS = ("row", "doi", "title", "status", "reason", "route", "file", "pages", "bytes", "sha256")
BLOCKERS = ("publisher_login", "human_verification", "no_entitlement", "unknown_prompt",
            "entry_not_confirmed", "iab_unavailable", "iab_permission", "session_tab_missing",
            "no_pdf_received", "file_not_saved", "user_request")
WAITING = ("browser_required", "paused")


def report(path, papers):
    # Preserve the previous CSV if a spreadsheet application has it locked.
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, newline="",
                                     encoding="utf-8-sig") as stream:
        tmp = Path(stream.name)
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        for paper in papers:
            cells = [str(paper.get(k, "")) for k in FIELDS]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
                             for v in cells])
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_verified(data, output, doi):
    stem = re.sub(r"[^a-z0-9_.-]+", "_", doi)[:95].rstrip(".")
    for n in range(1, 1001):
        path = output / (stem + ("" if n == 1 else f" ({n})") + ".pdf")
        try:
            target = path.open("xb")
        except FileExistsError:
            continue
        try:
            with target:
                target.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path.name
    raise ValueError("too_many_filename_collisions")


def verify(paper, path, output):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError("unexpected_delivery_path")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("delivery_changed")
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError("delivery_changed")
    proof = check_pdf(data, paper["doi"], paper["title"])
    if proof["status"] == "verified":
        proof["file"] = save_verified(data, output, paper["doi"])
    paper.update(reason="")
    paper.update(proof)


def begin_row(paper, path, output, api_only):
    if not paper["title"]:
        try:
            paper["title"] = resolve_title(paper["doi"])
        except ValueError as exc:
            paper.update(status="failed", reason=str(exc))
            return
    result = fetch_via_official_api(paper["doi"], path)
    if result["fetched"]:
        paper["route"] = result["route"]
        verify(paper, path, output)
    elif api_only:
        attempts = result.get("tried") or []
        reason = ";".join(t["route"] + ":" + t["reason"] for t in attempts)
        paper.update(status="failed", reason=reason or "no_api_pdf")
    else:
        paper.update(status="browser_required", route="browser")


def delivery(root, paper):
    return root / f"row-{paper['row']}.pdf"


def step(task, root, action, row, reason):
    papers, output = task["papers"], Path(task["output"])
    current = next((p for p in papers if p["status"] in WAITING), None)
    if action == "status":
        return current
    if action in ("start", "next"):
        # Repeating next while an IAB action is pending never requests the same PDF twice.
        if current:
            return current
        current = next((p for p in papers if p["status"] == "ready"), None)
        if current:
            begin_row(current, delivery(root, current), output, task["api_only"])
        return current
    if not current or current["row"] != row:
        raise ValueError("inactive_or_wrong_row")
    if action == "receive":
        if current["status"] == "paused":
            raise ValueError("resume_first")
        verify(current, delivery(root, current), output)
    elif action == "pause":
        current.update(status="paused", reason=reason)
    elif action == "resume":
        current.update(status="browser_required", reason="")
    elif action == "skip":
        current.update(status="skipped", reason=reason)
    return current


def run(action, *, run_id=None, row=None, reason="", doi=None, title="", file=None,
        output=None, api_only=False):
    if action == "start":
        papers = read_papers(doi=doi, title=title, file=file)
        output = (output or Path.home() / "Downloads").expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True)
        task = dict(output=str(output), papers=papers, api_only=api_only)
        run_id = secrets.token_hex(10)
    if not run_id or not re.fullmatch("[a-f0-9]{20}", run_id):
        raise ValueError("invalid_run_id")
    root = home() / "runs" / run_id
    db_path = root / "progress.sqlite3"
    if action == "start":
        root.mkdir(mode=0o700, parents=True)
    elif not db_path.is_file():
        raise ValueError("run_not_found")

    with closing(sqlite3.connect(db_path, timeout=1)) as db:
        db.execute("BEGIN IMMEDIATE")
        if action == "start":
            db.execute("CREATE TABLE progress (data TEXT)")
            db.execute("INSERT INTO progress VALUES (?)", (json.dumps(task),))
        else:
            task = json.loads(db.execute("SELECT data FROM progress").fetchone()[0])
        current = step(task, root, action, row, reason)
        db.execute("UPDATE progress SET data=?", (json.dumps(task),))
        db.commit()

    output = Path(task["output"])
    csv_path = output / f"download-{run_id}.csv"
    counts = Counter(p["status"] for p in task["papers"])
    result = dict(run_id=run_id, output=str(output), report=str(csv_path), counts=counts,
                  status="continue" if counts["ready"] else "complete")
    try:
        report(csv_path, task["papers"])
    except OSError:
        result.update(report=None, warning="close_csv_and_run_status")
    if current:
        result["paper"] = current
        if current["status"] in WAITING:
            key = current["doi"]
            result.update(status=current["status"], delivery_path=str(delivery(root, current)),
                          official_entry="https://doi.org/" + quote(key, safe="/"),
                          **classify_doi(key))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    source = start.add_mutually_exclusive_group(required=True)
    source.add_argument("--doi")
    source.add_argument("--file", type=Path)
    start.add_argument("--title", default="")
    start.add_argument("--output", type=Path)
    start.add_argument("--api-only", action="store_true")
    for action in ("next", "status", "receive", "pause", "resume", "skip"):
        cmd = actions.add_parser(action)
        cmd.add_argument("run_id")
        if action not in ("next", "status"):
            cmd.add_argument("row", type=int)
        if action in ("pause", "skip"):
            cmd.add_argument("reason", choices=BLOCKERS)
    try:
        result = run(**vars(parser.parse_args()))
    except (OSError, ValueError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch(r"\w+", str(exc)) else type(exc).__name__
        print(json.dumps({"error": code}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    # Keep interpreter paths inside Python. Legacy PowerShell can corrupt non-ASCII
    # paths passed through a command substitution, even for a working interpreter.
    if len(sys.argv) > 1 and sys.argv[1] not in ("--help", "-h"):
        if Path(sys.prefix) != home() / "runtime-v1":
            python = ensure_runtime()
            raise SystemExit(subprocess.call([python, str(Path(__file__).resolve()), *sys.argv[1:]]))
    raise SystemExit(main())
