from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from bridge import BridgeError, Queue

DOI = "10.1016/j.fixture.scholarflow"
TITLE = "An artificial article for stage-only PDF verification"


def _pdf(*pages: str) -> bytes:
    writer = PdfWriter()
    for page_text in pages:
        page = writer.add_blank_page(width=612, height=792)
        if page_text:
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                                    NameObject("/Subtype"): NameObject("/Type1"),
                                                    NameObject("/BaseFont"): NameObject("/Helvetica")})})})
            rows = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                    for line in page_text.splitlines()]
            stream = DecodedStreamObject()
            stream.set_data(("BT /F1 12 Tf 40 740 Td " + " 0 -15 Td ".join(f"({row}) Tj" for row in rows) + " ET").encode("ascii"))
            page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def document(doi=DOI, title=TITLE):
    return _pdf(title + "\nhttps://doi.org/" + doi, "Fixture only, not a real article")


def test_serial_dedup_restart_stage_and_export(tmp_path):
    q = Queue(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = list(pool.map(lambda _: Queue(tmp_path).enqueue(DOI.upper(), TITLE), range(8)))
    assert len({job["job_id"] for job in jobs}) == 1
    assert sum(not job["reused"] for job in jobs) == 1
    assert q.enqueue(DOI + "2", TITLE)["status"] == "queued"
    claim = q.claim()
    q = Queue(tmp_path)
    assert q.claim() == {"status": "busy_or_reconcile"}
    with pytest.raises(BridgeError, match="delivery_not_found"):
        q.receive(claim["job_id"], claim["attempt_id"])
    data = document()
    Path(claim["delivery_path"]).write_bytes(data)
    result = q.receive(claim["job_id"], claim["attempt_id"])
    assert result["status"] == "verified"
    assert (result["pages"], result["bytes"], result["sha256"]) == (2, len(data), hashlib.sha256(data).hexdigest())
    assert q.receive(claim["job_id"], claim["attempt_id"]) == result
    assert q.enqueue(DOI, TITLE)["status"] == "verified"
    path = tmp_path / "original.pdf"
    q.export(claim["job_id"], path)
    assert path.read_bytes() == data
    with pytest.raises(FileExistsError):
        q.export(claim["job_id"], path)
    assert q.claim()["doi"] == DOI + "2"


@pytest.mark.parametrize("fixture,status", [
    (lambda: b"<html>Not a PDF</html>", "invalid_pdf"),
    (lambda: document()[:-20], "invalid_pdf"),
    (lambda: re.sub(rb"(startxref\s+)\d+", rb"\g<1>1", document()), "invalid_pdf"),
    (lambda: document(doi=DOI + "2"), "pending_identity"),
    (lambda: document(title="An unrelated research article"), "pending_identity"),
])
def test_wrong_or_damaged_is_never_staged(tmp_path, fixture, status):
    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    job = q.claim()
    Path(job["delivery_path"]).write_bytes(fixture())
    assert q.receive(job["job_id"], job["attempt_id"])["status"] == status
    with pytest.raises(BridgeError, match="no_verified_pdf"):
        q.export(job["job_id"], tmp_path / "not-written.pdf")


def test_pause_expiry_and_cancel_refuse_late_receipt(tmp_path, monkeypatch):
    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    job = q.claim()
    key = (job["job_id"], job["attempt_id"])
    assert q.report(*key, "human_verification")["status"] == "paused"
    with pytest.raises(BridgeError, match="inactive_or_stale_attempt"):
        q.receive(job["job_id"], "0" * 48)
    monkeypatch.setattr("bridge.time.time", lambda: job["deadline"] + 1)
    assert q.status(job["job_id"])["status"] == "needs_reconcile"
    assert q.cancel(job["job_id"])["status"] == "cancelled_unconfirmed"
    Path(job["delivery_path"]).write_bytes(document())
    with pytest.raises(BridgeError, match="inactive_or_stale_attempt"):
        q.receive(*key)
    assert q.claim()["status"] == "busy_or_reconcile"
    assert q.confirm_stopped(job["job_id"])["status"] == "cancelled"
    assert not q.enqueue(DOI, TITLE)["reused"]
    assert q.claim()["attempt_id"] != key[1]


def test_cancel_during_validation_cannot_commit(tmp_path, monkeypatch):
    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    job = q.claim()
    Path(job["delivery_path"]).write_bytes(document())

    def validation(*_):
        q.cancel(job["job_id"])
        return {"status": "verified"}

    monkeypatch.setattr("bridge.check_pdf", validation)
    with pytest.raises(BridgeError, match="inactive_or_stale_attempt"):
        q.receive(job["job_id"], job["attempt_id"])


def test_refuses_hard_link(tmp_path):
    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    job = q.claim()
    other = tmp_path / "outside.pdf"
    other.write_bytes(document())
    Path(job["delivery_path"]).hardlink_to(other)
    with pytest.raises(BridgeError, match="unexpected_delivery_path"):
        q.receive(job["job_id"], job["attempt_id"])


def test_real_mcp_stdio_subprocess_claim_and_receive(tmp_path):
    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    with subprocess.Popen([sys.executable, str(Path(__file__).with_name("bridge.py")),
                           "--state-dir", str(tmp_path), "mcp"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True, encoding="utf-8") as proc:
        def call(method, params=None, ident=1):
            message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if ident:
                message["id"] = ident
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"] if ident else None

        try:
            assert call("initialize", {"protocolVersion": "2025-06-18"})["protocolVersion"] == "2025-06-18"
            call("notifications/initialized", ident=None)
            assert len(call("tools/list")["tools"]) == 4
            job = json.loads(call("tools/call", {"name": "claim_one"})["content"][0]["text"])
            args = {key: job[key] for key in ("job_id", "attempt_id")}
            Path(job["delivery_path"]).write_bytes(document())
            bad = call("tools/call", {"name": "receive_pdf", "arguments": {**args, "path": "other.pdf"}})
            assert bad["isError"]
            result = json.loads(call("tools/call", {"name": "receive_pdf", "arguments": args})["content"][0]["text"])
            assert result["status"] == "verified" and result["pages"] == 2
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
    assert proc.returncode == 0


def test_multi_publisher_classification_and_session_tab_missing(tmp_path):
    q = Queue(tmp_path)
    q.enqueue("10.1021/acs.jafc.1234567", "An ACS journal study on masked mycotoxins")
    job = q.claim()
    assert job["publisher"] == "acs"
    assert job["fast_script"] is None
    assert "pubs.acs.org" in job["allowed_article_hosts"]
    paused = q.report(job["job_id"], job["attempt_id"], "session_tab_missing")
    assert paused["status"] == "paused" and paused["reason"] == "session_tab_missing"


def test_publisher_keys_masking_and_official_api_fetch(tmp_path, monkeypatch):
    from io import BytesIO
    from publisher_api import get_masked_key_status, save_keys

    monkeypatch.delenv("ELSEVIER_API_KEY", raising=False)
    monkeypatch.delenv("WILEY_TDM_CLIENT_TOKEN", raising=False)
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)

    secret = "synthetic-test-value-3210"
    status = save_keys(tmp_path, {"elsevier_api_key": secret, "unpaywall_email": "lab@example.org"})
    els = next(item for item in status if item["id"] == "elsevier_api_key")
    assert els["configured"] is True and els["source"] == "file" and els["hint"] == "****3210"
    assert secret not in json.dumps(status)

    # Mock opener returning full 2-page PDF for Elsevier API
    pdf_bytes = document()
    seen_headers = {}

    class FakeResp:
        def __init__(self, payload: bytes, ctype: str = "application/pdf", code: int = 200):
            self._buf = BytesIO(payload)
            self.status = code
            self.headers = {"Content-Type": ctype}

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_opener(req, timeout=25):
        seen_headers.update(dict(req.header_items()))
        if "api.unpaywall.org" in req.full_url:
            return FakeResp(json.dumps({"best_oa_location": None}).encode(), "application/json")
        if "api.elsevier.com" in req.full_url:
            return FakeResp(pdf_bytes, "application/pdf")
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    q = Queue(tmp_path)
    q.enqueue(DOI, TITLE)
    job = q.claim()
    res = q.try_api(job["job_id"], job["attempt_id"], opener=fake_opener)
    assert res["api_fetched"] is True
    assert res["route"] == "elsevier_api"
    assert res["job"]["status"] == "verified"
    assert res["job"]["pages"] == 2
    assert seen_headers.get("X-els-apikey") == secret

    # Clearing key removes it cleanly
    cleared = save_keys(tmp_path, {"elsevier_api_key": ""})
    assert next(item for item in cleared if item["id"] == "elsevier_api_key")["configured"] is False
    assert get_masked_key_status(tmp_path)[0]["configured"] is False


def test_wait_for_job_wakes_on_enqueue_timeout_and_busy(tmp_path):
    from threading import Thread
    import time as _time

    q = Queue(tmp_path)
    # 1. Empty queue times out cleanly
    timed = q.wait_for_job(timeout_seconds=1, poll_interval=0.05)
    assert timed["status"] == "wait_timeout"

    # 2. Enqueue from another thread wakes wait_for_job quickly
    def delayed_enqueue():
        _time.sleep(0.15)
        Queue(tmp_path).enqueue(DOI, TITLE)

    worker = Thread(target=delayed_enqueue, daemon=True)
    worker.start()
    t0 = _time.monotonic()
    claimed = q.wait_for_job(timeout_seconds=5, poll_interval=0.05)
    elapsed = _time.monotonic() - t0
    worker.join(timeout=2)
    assert claimed["status"] == "claimed" and claimed["doi"] == DOI
    assert claimed["fast_script"] == "sciencedirect_iab"
    assert elapsed < 2.0

    # 3. While active, wait_for_job immediately returns busy_or_reconcile without blocking
    t1 = _time.monotonic()
    busy = q.wait_for_job(timeout_seconds=5, poll_interval=0.05)
    assert busy == {"status": "busy_or_reconcile"}
    assert _time.monotonic() - t1 < 0.5
