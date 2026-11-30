"""Offline local reading/indexing; PDF inputs are synthetic."""
from __future__ import annotations

import hashlib
import io
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from mycotoxin_search.ui import scholar_fulltext as fulltext
from mycotoxin_search.ui.scholar_fulltext import FulltextError, ScholarFulltext


def _pdf(*pages: str, encrypt: bool = False) -> bytes:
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
    if encrypt:
        writer.encrypt("synthetic-fixture-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def archive(tmp_path):
    value = ScholarFulltext(tmp_path)
    value.initialize()
    return value


def test_worker_text_and_index_survive_restart(archive, tmp_path, monkeypatch):
    data = _pdf('First page search phrase.\nWrap text "citation" here.', '', 'Third page contains a separate passage.')
    sha256 = _digest(data)
    assert archive.summaries({1: sha256})[1]["status"] == "pdf_downloaded"
    assert archive.text(1, sha256) is None
    summary = archive.process(1, sha256, data)
    assert summary["status"] == "indexed" and summary["pipeline_step"] == "done"
    assert summary["chunks_count"] == 2 and summary["page_count"] == 3 and summary["text_page_count"] == 2
    text = archive.text(1, sha256)
    assert [p["page"] for p in text["pages"]] == [1, 2, 3] and text["empty_pages"] == [2]
    assert "[PDF 第 3 页]\nThird page" in text["full_text"]
    assert archive.search(1, sha256, 'SEPARATE passage') == [
        {"page": 3, "chunk_index": 1, "text": 'Third page contains a separate passage.'}]
    assert archive.search(1, sha256, 'phrase. Wrap text')[0]["page"] == 1
    assert archive.search(1, sha256, '"citation"')[0]["page"] == 1
    assert archive.search(1, sha256, 'search OR separate') == []
    assert archive.search(1, sha256, 'F*') == []

    # Restart and a repeated exact processing request must not extract again.
    def forbidden(_data):
        pytest.fail("unchanged PDF must not be extracted again")

    monkeypatch.setattr(fulltext, '_extract_pages', forbidden)
    restarted = ScholarFulltext(tmp_path)
    restarted.initialize()
    assert restarted.process(1, sha256, data) == summary
    assert restarted.search(1, sha256, 'page', limit=1)[0]['page'] == 1
    assert restarted.text(2, sha256) is None
    different = _digest(b'different file')
    assert restarted.text(1, different) is None
    assert restarted.summaries({1: different})[1]['status'] == 'pdf_downloaded'
    with pytest.raises(FulltextError) as invalid:
        restarted.search(1, different, 'page')
    assert invalid.value.code == 'fulltext_not_indexed' and invalid.value.status == 409


@pytest.mark.parametrize(('data', 'code'), [
    (_pdf('', '123'), 'needs_ocr'),
    (_pdf('Encrypted synthetic text.', encrypt=True), 'encrypted_pdf'),
    (b'%PDF-1.7\nthis is a synthetic malformed PDF', 'invalid_pdf'),
])
def test_failed_parse_remains_explicit(archive, data, code, monkeypatch):
    digest = _digest(data)
    with pytest.raises(FulltextError) as invalid:
        archive.process(1, digest, data)
    assert invalid.value.code == code and invalid.value.status == 422
    summary = archive.summaries({1: digest})[1]
    assert summary["fulltext_state"] == code and summary["pipeline_step"] == 'failed'
    assert not summary["has_text"] and summary["chunks_count"] == 0 and summary["pipeline_error"]
    assert archive.text(1, digest) is None
    monkeypatch.setattr(fulltext, '_extract_pages', lambda _: pytest.fail('deterministic failure must be cached'))
    with pytest.raises(FulltextError) as repeated:
        archive.process(1, digest, data)
    assert repeated.value.code == code


@pytest.mark.parametrize(('stage', 'code', 'trigger'), [
    ("parsed", "chunk_failed", "BEFORE INSERT ON fulltext_chunks"),
    ("chunked", "index_failed", "BEFORE UPDATE OF stage ON fulltext_documents WHEN NEW.stage='indexed'"),
])
def test_readable_after_later_stage_failure_and_selective_retry(archive, tmp_path, stage, code, trigger, monkeypatch):
    data = _pdf('Preserved synthetic text. The retry should resume without reparsing.')
    digest = _digest(data)
    with archive._db(write=True) as db:
        db.execute(f"CREATE TRIGGER fail_stage {trigger} BEGIN SELECT RAISE(ABORT,'SENTINEL'); END;")
    with pytest.raises(FulltextError) as failure:
        archive.process(1, digest, data)
    assert failure.value.code == code and 'SENTINEL' not in str(failure.value)
    assert archive.summaries({1: digest})[1]['status'] == stage
    assert archive.text(1, digest)['pages'][0]['text'].startswith('Preserved')
    assert not archive.text(1, digest)['indexed']
    with pytest.raises(FulltextError) as unavailable:
        archive.search(1, digest, 'synthetic')
    assert unavailable.value.code == 'fulltext_not_indexed'

    with archive._db(write=True) as db:
        # If the index transaction failed after adding postings they must be gone.
        assert db.execute("SELECT count(*) FROM fulltext_keywords WHERE fulltext_keywords MATCH 'synthetic'").fetchone()[0] == 0
        db.execute('DROP TRIGGER fail_stage')
    restarted = ScholarFulltext(tmp_path)
    restarted.initialize()
    monkeypatch.setattr(fulltext, '_extract_pages', lambda _: pytest.fail('parser must not rerun'))
    if stage == 'chunked':
        monkeypatch.setattr(restarted, '_save_chunks', lambda *_: pytest.fail('chunks must not be rebuilt'))
    assert restarted.process(1, digest, data)['status'] == 'indexed'
    assert len(restarted.search(1, digest, 'synthetic')) == 1


def test_input_hash_size_and_timeout_are_bounded(archive, monkeypatch):
    data = _pdf('Test of the worker boundary and redacted exception.')
    digest = _digest(data)
    with pytest.raises(FulltextError) as wrong:
        archive.process(1, 'f' * 64, data)
    assert wrong.value.code == 'pdf_digest_mismatch'
    with monkeypatch.context() as patch:
        patch.setattr(fulltext.worker, 'MAX_PDF_BYTES', len(data) - 1)
        with pytest.raises(FulltextError) as too_big:
            archive.process(1, digest, data)
        assert too_big.value.status == 413

    def timed_out(command, **kwargs):
        assert command[1:3] == ['-I', '-B']
        assert kwargs['timeout'] == fulltext.worker.MAX_EXTRACT_SECONDS > 0
        assert kwargs['input'] is data and kwargs['stderr'] == subprocess.DEVNULL
        assert 'TEST_API_SECRET' not in kwargs['env']
        raise subprocess.TimeoutExpired('private trace', kwargs['timeout'])

    monkeypatch.setenv('TEST_API_SECRET', 'do not inherit')
    with monkeypatch.context() as patch:
        patch.setattr(fulltext.subprocess, 'run', timed_out)
        with pytest.raises(FulltextError) as timeout:
            archive.process(1, digest, data)
        assert timeout.value.code == 'pdf_parse_timeout' and 'private' not in str(timeout.value)
        assert archive.summaries({1: digest})[1]['pipeline_step'] == 'failed'
    assert archive.process(1, digest, data)['status'] == 'indexed'


def test_page_boundaries_literal_cjk_and_worker_concurrency(archive, monkeypatch):
    entered = Event()
    release = Event()
    data = b'%PDF-1.7\ntest'
    digest = _digest(data)

    def extract(_data):
        entered.set()
        assert release.wait(5)
        return ['page boundary ' + 'filler word ' * 200 + '尾页酶解', '代谢物的另一页 starts']

    monkeypatch.setattr(fulltext, '_extract_pages', extract)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(archive.process, 1, digest, data)
        try:
            assert entered.wait(5)
            assert archive.summaries({1: digest})[1]['pipeline_step'] == 'parsing_pdf'
            with pytest.raises(FulltextError) as busy:
                archive.process(2, digest, data)
            assert busy.value.code == 'fulltext_busy'
        finally:
            release.set()
        assert future.result(timeout=5)['status'] == 'indexed'
    assert archive.search(1, digest, '酶解')[0]['page'] == 1
    assert archive.search(1, digest, '代谢物')[0]['page'] == 2
    assert not archive.search(1, digest, '酶解 代谢物')
    for value in ('', 'a' * 121, 'invalid\x00keyword'):
        with pytest.raises(FulltextError) as invalid:
            archive.search(1, digest, value)
        assert invalid.value.code == 'invalid_keyword'


def test_database_cannot_escape_project(tmp_path):
    project = tmp_path / 'project'
    external = tmp_path / 'external'
    archive = ScholarFulltext(project)
    archive.path = external / archive.path.name
    with pytest.raises(FulltextError) as invalid:
        archive.initialize()
    assert invalid.value.code == 'unsafe_fulltext_path' and not external.exists()
