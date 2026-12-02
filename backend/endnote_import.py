"""
Bridge to the EndNote utilities repository's importer (decision 0025).

The one-click export no longer opens a .enw file in EndNote (EndNote's Refer import has no
duplicate check and sets no Label). Instead it stages one .enw and one PDF per paper in a
batch folder and runs the EndNote repo's command-line importer on it:

    <ENDNOTE_UTILS_DIR>/.venv/bin/python -m endnote_utils import run --folder <batch> --assign <json>
    <ENDNOTE_UTILS_DIR>/.venv/bin/python -m endnote_utils import trash --rows <json>

`import run` skips titles already in the library, backs up the library, imports the rest as
EndNote XML, copies and attaches each PDF and sets the Label. `--assign` names the exact
.enw -> PDF pairs, so the importer's fuzzy PDF matching is not relied on. Both commands print
their result as one `RESULT {json}` line on stdout and errors as `ERROR <message>` on stderr
with exit status 1.

Google Scholar .enw files go through the same importer from the menu bar app, so both
sources are imported the same way.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import config


class EndNoteImportError(Exception):
    """The importer could not be run, failed, or returned no readable result."""


def _python() -> Path:
    """The EndNote repo's own interpreter; its dependencies (pymupdf, rapidfuzz) live there."""
    return Path(config.ENDNOTE_UTILS_DIR).expanduser() / ".venv" / "bin" / "python"


def _run_cli(args: List[str], timeout: Optional[int] = None) -> Dict[str, Any]:
    """
    Runs `python -m endnote_utils <args>` in the EndNote repo and returns the parsed
    `RESULT {json}` object. Raises EndNoteImportError with the importer's own message
    on any failure.
    """
    repo = Path(config.ENDNOTE_UTILS_DIR).expanduser()
    python = _python()
    if not python.is_file():
        raise EndNoteImportError(
            f"EndNote importer not found: {python} does not exist. "
            f"Set ENDNOTE_UTILS_DIR to the EndNote utilities repository."
        )

    try:
        proc = subprocess.run(
            [str(python), "-m", "endnote_utils", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout or config.ENDNOTE_IMPORT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise EndNoteImportError(
            f"EndNote import did not finish within {timeout or config.ENDNOTE_IMPORT_TIMEOUT_SECONDS}s"
        )

    if proc.returncode != 0:
        # The CLI reports handled errors as 'ERROR <message>' on stderr; show the last
        # lines otherwise (e.g. a Python traceback).
        err_lines = [line for line in proc.stderr.splitlines() if line.strip()]
        handled = [line[len("ERROR "):] for line in err_lines if line.startswith("ERROR ")]
        message = handled[-1] if handled else " | ".join(err_lines[-3:]) or f"exit status {proc.returncode}"
        raise EndNoteImportError(message)

    # The importer also prints progress lines; the result is the last 'RESULT ' line.
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("RESULT "):
            try:
                return json.loads(line[len("RESULT "):])
            except json.JSONDecodeError as e:
                raise EndNoteImportError(f"Unreadable importer result: {e}")
    raise EndNoteImportError("The importer printed no result line")


def import_batch(batch_dir: Path, assign: Dict[str, Optional[str]]) -> List[Dict[str, Any]]:
    """
    Imports the references in `batch_dir` into the configured EndNote library.

    assign: {".enw file name": "PDF file name" | None} for every reference, so each PDF goes
    to exactly the reference it was downloaded for.

    Returns the importer's rows, one per .enw: status "imported" | "duplicate" | "failed",
    record number, label, verified, detail, enw_path, pdf_path.
    """
    result = _run_cli([
        "import", "run",
        "--folder", str(batch_dir),
        "--assign", json.dumps(assign, ensure_ascii=False),
    ])
    rows = result.get("rows")
    if not isinstance(rows, list):
        raise EndNoteImportError("The importer result has no rows")
    return rows


def trash_imported(rows: List[Dict[str, Any]]) -> List[str]:
    """
    Moves the .enw and PDF of every verified row to the Trash (the importer's own step).
    Duplicates and failed rows are not verified, so their files stay in the batch folder.
    """
    if not any(r.get("verified") for r in rows):
        return []
    result = _run_cli(["import", "trash", "--rows", json.dumps(rows, ensure_ascii=False)], timeout=120)
    return list(result.get("trashed") or [])


def count_statuses(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """{"imported": n, "duplicate": n, "failed": n} from the importer's rows."""
    counts = {"imported": 0, "duplicate": 0, "failed": 0}
    for row in rows:
        status = row.get("status")
        if status in counts:
            counts[status] += 1
        else:
            counts["failed"] += 1
    return counts
