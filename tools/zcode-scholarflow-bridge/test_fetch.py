"""Offline behavior of direct downloads, separate from the optional MCP queue."""
import csv
from pathlib import Path
import pytest

import fetch
from test_bridge import document, DOI, TITLE


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHOLARFLOW_FETCH_HOME", str(tmp_path / "private"))
    monkeypatch.setattr(fetch, "fetch_via_official_api", lambda *_: {"fetched": False})
    monkeypatch.setattr(fetch, "resolve_title", lambda _: pytest.fail("unexpected DOI lookup"))


def read_report(result):
    with open(result["report"], encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_doi_only_api_verifies_and_never_overwrites(tmp_path, monkeypatch):
    def api(doi, path):
        assert doi == DOI
        path.write_bytes(document())
        return {"fetched": True, "route": "unpaywall_oa"}

    monkeypatch.setattr(fetch, "fetch_via_official_api", api)
    monkeypatch.setattr(fetch, "resolve_title", lambda doi: TITLE if doi == DOI else "")
    saved = tmp_path / (DOI.replace("/", "_") + ".pdf")
    saved.write_bytes(b"other")
    res = fetch.run("start", doi="https://doi.org/" + DOI.upper(), output=tmp_path)
    assert res["status"] == "complete" and res["counts"] == {"verified": 1}
    row, = read_report(res)
    assert (row["route"], row["pages"], row["title"]) == ("unpaywall_oa", "2", TITLE)
    assert saved.read_bytes() == b"other"
    assert (tmp_path / row["file"]).read_bytes() == document()


def test_batch_pause_resume_then_wrong_article(tmp_path):
    source = tmp_path / "清单.tsv"
    source.write_text(f"doi\ttitle\n{DOI}\t{TITLE}\n{DOI}\t{TITLE}\nbad\n{DOI}2\t{TITLE}\n",
                      encoding="utf-8")
    result = fetch.run("start", file=source, output=tmp_path)
    run_id = result["run_id"]
    assert result["status"] == "browser_required"
    assert result["paper"]["row"] == 2
    assert fetch.run("pause", run_id=run_id, row=2, reason="human_verification")["status"] == "paused"
    assert fetch.run("next", run_id=run_id)["status"] == "paused"
    with pytest.raises(ValueError, match="resume_first"):
        fetch.run("receive", run_id=run_id, row=2)
    delivery = Path(result["delivery_path"])
    assert fetch.run("resume", run_id=run_id, row=2)["delivery_path"] == str(delivery)
    delivery.write_bytes(document())
    assert fetch.run("receive", run_id=run_id, row=2)["status"] == "continue"
    article = fetch.run("next", run_id=run_id)
    assert article["paper"]["row"] == 5
    with pytest.raises(ValueError, match="inactive_or_wrong_row"):
        fetch.run("receive", run_id=run_id, row=2)
    Path(article["delivery_path"]).write_bytes(document())
    last = fetch.run("receive", run_id=run_id, row=5)
    assert last["status"] == "complete"
    assert [r["status"] for r in read_report(last)] == ["verified", "duplicate", "invalid", "pending_identity"]
    assert len(list(tmp_path.glob("*.pdf"))) == 1


def test_metadata_failure_preserves_following_rows(tmp_path, monkeypatch):
    def unavailable(_):
        raise ValueError("metadata_unavailable")

    monkeypatch.setattr(fetch, "resolve_title", unavailable)
    source = tmp_path / "input.csv"
    source.write_text(f"doi,title\n{DOI},\n{DOI}2,+formula text\n", encoding="utf-8")
    res = fetch.run("start", file=source, output=tmp_path, api_only=True)
    assert res["paper"]["reason"] == "metadata_unavailable"
    last = fetch.run("next", run_id=res["run_id"])
    assert last["status"] == "complete" and last["counts"] == {"failed": 2}
    assert read_report(last)[1]["title"] == "'+formula text"
    assert not list(tmp_path.glob("*.pdf"))
