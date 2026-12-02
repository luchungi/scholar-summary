"""
The one-click EndNote export through the EndNote repo's importer (decision 0025).

The importer itself is never run here: the endpoint tests stub backend.endnote_import, and
the bridge tests point ENDNOTE_UTILS_DIR at a fake repository whose ".venv/bin/python" is a
small shell script that prints what the real CLI would.
"""

import json
import stat
import sys
from pathlib import Path

# The repository root must come before backend/ on sys.path (test_citation_service.py
# inserts backend/), or backend.services' `from main import ...` finds backend/main.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import config
# backend.main first: importing it builds the backend package in the order the app uses.
from backend import main as backend_main
from backend import endnote_import
from backend.models import Paper


# --- endpoint ---------------------------------------------------------------------------

@pytest.fixture
def session(monkeypatch, tmp_path):
    """Three papers: two whose metadata gives the same file name base, one without a PDF."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(backend_main.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(backend_main.openreview_client, "reset_login_failure", lambda: None)
    monkeypatch.setattr(backend_main, "resolve_pdf_url",
                        lambda url, title: None if "nopdf" in url else url + ".pdf")
    monkeypatch.setattr(backend_main, "download_pdf_bytes", lambda url: b"%PDF-1.4 test")
    monkeypatch.setattr(backend_main, "resolve_paper_metadata", lambda url, title, report_path: {
        "title": title, "authors": ["Doe, Jane"], "year": "2026",
        "journal": "arXiv preprint arXiv:2611.00001", "url": url, "ref_type": "Journal Article",
    })
    with Session(engine) as db:
        db.add(Paper(id=1, title="Same Words Here", url="https://arxiv.org/abs/2611.00001", status="success"))
        db.add(Paper(id=2, title="Same Words Here", url="https://arxiv.org/abs/2611.00002", status="success"))
        db.add(Paper(id=3, title="Paywalled", url="https://example.com/nopdf", status="success"))
        db.commit()
        yield db


def _export(session, ids=(1, 2, 3)):
    return backend_main.endnote_export(backend_main.EndNoteExportRequest(paper_ids=list(ids)), session)


def test_export_stages_unique_pairs_and_no_combined_file(session, monkeypatch):
    seen = {}

    def fake_import(batch_dir, assign):
        seen["dir"], seen["assign"] = Path(batch_dir), dict(assign)
        seen["files"] = sorted(p.name for p in Path(batch_dir).iterdir())
        return [{"title": "t", "status": "imported", "verified": True}] * 3

    monkeypatch.setattr(endnote_import, "import_batch", fake_import)
    monkeypatch.setattr(endnote_import, "trash_imported", lambda rows: [])
    result = _export(session)

    # Two papers with the same author, year and title words no longer overwrite each other.
    assert seen["assign"] == {
        "Doe_2026_Same_Words_Here.enw": "Doe_2026_Same_Words_Here.pdf",
        "Doe_2026_Same_Words_Here_2.enw": "Doe_2026_Same_Words_Here_2.pdf",
        "Doe_2026_Paywalled.enw": None,
    }
    # The importer reads every .enw in the folder as one record, so no citations_all.enw.
    assert "citations_all.enw" not in seen["files"]
    # The importer attaches the PDF itself: no %> line.
    for name in seen["assign"]:
        assert "%>" not in (seen["dir"] / name).read_text()
    assert result["status"] == "success" and result["imported"] == 3
    assert result["with_pdf_count"] == 2 and result["citation_only_count"] == 1


def test_export_reports_duplicates_and_trashes_only_verified(session, monkeypatch):
    rows = [
        {"title": "A", "status": "imported", "record": 10, "label": "doe2026same", "verified": True},
        {"title": "B", "status": "duplicate", "record": 4, "verified": False,
         "detail": "already in library as #4"},
        {"title": "C", "status": "failed", "record": 11, "verified": False, "detail": "attach failed"},
    ]
    trashed_with = []
    monkeypatch.setattr(endnote_import, "import_batch", lambda d, a: rows)
    monkeypatch.setattr(endnote_import, "trash_imported", lambda r: trashed_with.append(r) or ["x.enw"])
    result = _export(session)

    assert (result["imported"], result["duplicates"], result["failed"]) == (1, 1, 1)
    assert trashed_with == [rows]  # the importer's own trash step decides by `verified`
    summary = (Path(result["batch_dir"]) / "export_summary.txt").read_text()
    assert "[DUPLICATE] #4 B (already in library as #4)" in summary
    assert "[IMPORTED] #10 [doe2026same] A" in summary
    assert "1 imported, 1 already in the library, 1 failed" in summary


def test_import_failure_leaves_folder_and_returns_error(session, monkeypatch):
    def failing(batch_dir, assign):
        raise endnote_import.EndNoteImportError("EndNote library is not open")

    trashed = []
    monkeypatch.setattr(endnote_import, "import_batch", failing)
    monkeypatch.setattr(endnote_import, "trash_imported", lambda r: trashed.append(r))
    result = _export(session)

    assert result["status"] == "import_failed"
    assert result["error"] == "EndNote library is not open"
    assert trashed == []  # nothing trashed
    names = {p.name for p in Path(result["batch_dir"]).iterdir()}
    assert {"Doe_2026_Same_Words_Here.enw", "Doe_2026_Same_Words_Here.pdf", "export_summary.txt"} <= names
    assert "IMPORT FAILED: EndNote library is not open" in (
        Path(result["batch_dir"]) / "export_summary.txt").read_text()


def test_export_never_opens_endnote_directly(session, monkeypatch):
    """No fallback to the old double-click import (0025)."""
    opened = []
    monkeypatch.setattr(backend_main.subprocess, "Popen", lambda *a, **kw: opened.append(a))
    monkeypatch.setattr(endnote_import, "import_batch",
                        lambda d, a: (_ for _ in ()).throw(endnote_import.EndNoteImportError("x")))
    _export(session)
    assert opened == []


# --- bridge to the importer's command line -------------------------------------------------

@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A fake EndNote repo whose python prints `stdout`, `stderr` and exits with `code`,
    and logs its arguments to args.json."""
    repo = tmp_path / "EndNote"
    (repo / ".venv" / "bin").mkdir(parents=True)
    monkeypatch.setattr(config, "ENDNOTE_UTILS_DIR", str(repo))

    def program(stdout="", stderr="", code=0):
        script = repo / ".venv" / "bin" / "python"
        log = repo / "args.json"
        script.write_text(
            "#!/bin/sh\n"
            f"/usr/bin/env python3 -c 'import json,sys; json.dump(sys.argv[1:], open(\"{log}\",\"w\"))' \"$@\"\n"
            f"cat <<'OUT'\n{stdout}\nOUT\n"
            f"cat >&2 <<'ERR'\n{stderr}\nERR\n"
            f"exit {code}\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return log

    return program


def test_bridge_parses_result_line_after_progress_output(fake_repo, tmp_path):
    rows = [{"title": "T", "status": "imported", "verified": True}]
    log = fake_repo(stdout="Opening library ...\nEndNote Library: {'imported': 1}\nRESULT " + json.dumps({"rows": rows}))
    assert endnote_import.import_batch(tmp_path, {"a.enw": "a.pdf", "b.enw": None}) == rows
    args = json.loads(log.read_text())
    assert args[:5] == ["-m", "endnote_utils", "import", "run", "--folder"]
    assert json.loads(args[args.index("--assign") + 1]) == {"a.enw": "a.pdf", "b.enw": None}


def test_bridge_reports_the_importers_error_message(fake_repo, tmp_path):
    fake_repo(stderr="ERROR Expected 2 new records, found 1", code=1)
    with pytest.raises(endnote_import.EndNoteImportError, match="Expected 2 new records, found 1"):
        endnote_import.import_batch(tmp_path, {"a.enw": None})


def test_bridge_without_result_line_is_an_error(fake_repo, tmp_path):
    fake_repo(stdout="something else")
    with pytest.raises(endnote_import.EndNoteImportError, match="no result line"):
        endnote_import.import_batch(tmp_path, {"a.enw": None})


def test_bridge_missing_repo_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ENDNOTE_UTILS_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(endnote_import.EndNoteImportError, match="importer not found"):
        endnote_import.import_batch(tmp_path, {"a.enw": None})


def test_trash_skipped_when_nothing_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ENDNOTE_UTILS_DIR", str(tmp_path / "nowhere"))  # would raise if called
    assert endnote_import.trash_imported([{"status": "duplicate", "verified": False}]) == []


def test_trash_passes_rows_to_the_importer(fake_repo):
    log = fake_repo(stdout='RESULT {"trashed": ["/x/a.enw", "/x/a.pdf"]}')
    rows = [{"status": "imported", "verified": True, "enw_path": "/x/a.enw", "pdf_path": "/x/a.pdf"}]
    assert endnote_import.trash_imported(rows) == ["/x/a.enw", "/x/a.pdf"]
    args = json.loads(log.read_text())
    assert args[:4] == ["-m", "endnote_utils", "import", "trash"]
    assert json.loads(args[args.index("--rows") + 1]) == rows
