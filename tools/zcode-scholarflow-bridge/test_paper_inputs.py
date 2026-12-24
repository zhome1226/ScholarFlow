import pytest
from openpyxl import Workbook

from paper_inputs import read_papers


def test_single_and_headerless_text(tmp_path):
    single = read_papers(doi="https://doi.org/10.1000/ABC")
    assert single == [dict(row=1, doi="10.1000/abc", title="", status="ready", reason="")]
    path = tmp_path / "papers.txt"
    path.write_text("doi:10.1000/ABC\n\nbad\n10.1000/abc\n", encoding="utf-8-sig")
    rows = read_papers(file=path)
    assert rows[0] == single[0]
    assert [(r["row"], r["status"], r["reason"]) for r in rows[1:]] == [
        (3, "invalid", "invalid_doi"), (4, "duplicate", "duplicate_of_row_1")]


def test_excel_first_sheet_formula_and_missing_doi(tmp_path):
    path = tmp_path / "papers.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["ID", "题名", " DOI "])
    sheet.append([1, "A sample paper", "10.1000/example"])
    sheet.append([2, "Unknown article", None])
    sheet.append([3, '=CONCAT("Sample"," title")', "10.1000/formula"])
    sheet.append([4, "", "10.1000/title-lookup"])
    book.create_sheet().append(["10.1000/ignored"])
    book.save(path)
    rows = read_papers(file=path)
    assert len(rows) == 4 and rows[0]["title"] == "A sample paper"
    assert rows[1]["reason"] == "missing_doi"
    assert rows[2]["reason"] == "formula_or_cell_error" and not rows[2]["title"]
    assert rows[3]["status"] == "ready" and not rows[3]["title"]


def test_csv_multiline_and_tsv_limit(tmp_path):
    path = tmp_path / "papers.csv"
    path.write_text('Title,DOI\n"A paper,\ncontinued",10.1000/abc\n=1+2,10.1000/bad\n', encoding="utf8")
    rows = read_papers(file=path)
    assert rows[0]["title"] == "A paper, continued"
    assert rows[1]["row"] == 4 and rows[1]["status"] == "invalid"
    path = tmp_path / "papers.tsv"
    path.write_text("DOI\tOther\n" + "10.1000/abc\tNote\n" * 200, encoding="utf8")
    rows = read_papers(file=path)
    assert len(rows) == 200 and rows[0]["title"] == ""
    with path.open("a", encoding="utf8") as stream:
        stream.write("10.1000/extra\n")
    with pytest.raises(ValueError, match="200"):
        read_papers(file=path)
