"""
CLI entry point for launching the lightweight Scholar Summary Textual TUI.

Usage:
    uv run scholar-tui
    uv run python -m tui
"""
from __future__ import annotations

from pathlib import Path
import sys


def _ensure_repo_root_on_path() -> None:
    """Ensures project-root modules (`config`, `agent`, `backend`, etc.) are importable."""
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def _ensure_paper_columns() -> None:
    """
    Applies the same lightweight SQLite schema migrations as backend/main.py
    without importing FastAPI or uvicorn (keeping memory usage minimal).
    """
    from sqlalchemy import text
    from backend.database import engine

    with engine.begin() as conn:
        cursor = conn.execute(text("PRAGMA table_info(paper)"))
        columns = [row[1] for row in cursor.fetchall()]
        if "quality_rating" not in columns:
            conn.execute(text("ALTER TABLE paper ADD COLUMN quality_rating FLOAT"))
        if "relevance_rating" not in columns:
            conn.execute(text("ALTER TABLE paper ADD COLUMN relevance_rating FLOAT"))
        if "skip_reason" not in columns:
            conn.execute(text("ALTER TABLE paper ADD COLUMN skip_reason TEXT"))


def main() -> None:
    """Initializes the SQLite DB, reconciles stale runs, and runs the Textual TUI."""
    _ensure_repo_root_on_path()

    # Import only lightweight DB/service modules (never FastAPI or uvicorn).
    from backend.database import create_db_and_tables
    from backend.services import reconcile_stale_runs
    from tui.app import ScholarTUI

    create_db_and_tables()
    _ensure_paper_columns()
    reconciled = reconcile_stale_runs()

    app = ScholarTUI(reconciled_count=reconciled)
    exit_message = app.run()
    if exit_message:
        print(exit_message)


if __name__ == "__main__":
    main()
