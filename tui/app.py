"""
Lightweight Textual TUI review runner for Scholar Summary.

Designed to keep memory usage low while a local LLM (oMLX or LM Studio) occupies
most of unified RAM. Provides four tabs:
  1. Sync Alerts      - fetch Gmail Scholar alerts (all unticked by default) & review
  2. Custom Review    - review local PDF paths (non-destructive) and/or URLs
  3. Failed & Skipped - inspect failures/skips, retry, scan ~/Downloads by DOI
  4. Run Logs         - live [Triage] and [Slot N] streaming output

Exiting automatically unloads the active LLM model (leaving server lifecycle
outside the app) so the user can open the web UI to read reports with KaTeX.
"""
from __future__ import annotations

from pathlib import Path
import queue
import subprocess
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
import webbrowser

from sqlmodel import Session, select
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    DirectoryTree,
    Footer,
    Header,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from backend import services
from backend.database import engine
from backend.models import Paper, Run
import paper_store
from tui.inputs import openable_url_for_paper, parse_custom_inputs
from tui.llm_detector import DetectedLLM, detect_loaded_llm, unload_detected_model


def _format_match_badge(link: Dict[str, Any]) -> str:
    """Formats the Decision 19 history annotation badge for a Gmail alert link."""
    prev = link.get("previous_status")
    if not prev:
        return "New"
    match_type = link.get("match_type")
    how = (
        "same link"
        if match_type == "url"
        else "same ID"
        if match_type == "id"
        else "similar title"
    )
    if prev == "success":
        return f"Analyzed ({how})"
    if prev == "skipped":
        return f"Skipped ({how})"
    return f"Failed ({how})"


def _list_failed_and_skipped() -> List[Paper]:
    """Queries SQLite for all failed or skipped papers, newest first."""
    with Session(engine) as session:
        stmt = (
            select(Paper)
            .where(Paper.status.in_(["failed", "skipped"]))
            .order_by(Paper.date_processed.desc())
        )
        return list(session.exec(stmt).all())


def _get_run_summary(run_id: int) -> Optional[Run]:
    """Fetches a Run row by ID to report final counts after completion."""
    with Session(engine) as session:
        return session.get(Run, run_id)


def _open_in_browser(url: str) -> None:
    """Opens a URL in the system default browser (uses `open` on macOS)."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", url])
    else:
        webbrowser.open(url)


class PdfDirectoryTree(DirectoryTree):
    """DirectoryTree filtered to show only folders and PDF files (no dotfiles)."""

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        for path in paths:
            if path.name.startswith("."):
                continue
            if path.is_dir() or path.suffix.lower() == ".pdf":
                yield path


class ConfirmQuitModal(ModalScreen[bool]):
    """Confirmation dialog shown when quitting while a review batch is running."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, run_id: int) -> None:
        super().__init__()
        self._run_id = run_id

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-dialog"):
            yield Static("Active Review Run", id="modal-title")
            yield Static(
                f"Run #{self._run_id} is still in progress.\n\n"
                "Interrupt the run (marking it failed), unload the active LLM model, and quit?",
                id="modal-body",
            )
            with Horizontal(id="modal-buttons"):
                yield Button("Cancel", id="btn-cancel-quit")
                yield Button("Interrupt, Unload & Quit", variant="error", id="btn-confirm-quit")

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#btn-cancel-quit")
    def _on_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#btn-confirm-quit")
    def _on_confirm(self) -> None:
        self.dismiss(True)


class UnloadingModal(ModalScreen[None]):
    """Brief progress dialog displayed while unloading the resident LLM on exit."""

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-dialog"):
            yield Static("Exiting Scholar Summary", id="modal-title")
            yield Static(self._message, id="modal-body")


class ScholarTUI(App[Optional[str]]):
    """
    Main Textual TUI application for running paper reviews cleanly in a terminal.

    Accepts optional injectable callables (`detect_llm_fn`, `unload_llm_fn`,
    `fetch_alerts_fn`, `start_run_fn`, `scan_pdfs_fn`, `list_failed_fn`,
    `open_url_fn`) so headless Textual tests can run without external services.
    """

    TITLE = "Scholar Summary"
    SUB_TITLE = "Lightweight Terminal Review Runner"
    CSS_PATH = "app.tcss"

    BINDINGS = [
        Binding("1", "switch_tab('tab-sync')", "1:Sync"),
        Binding("2", "switch_tab('tab-custom')", "2:Custom"),
        Binding("3", "switch_tab('tab-failed')", "3:Failed"),
        Binding("4", "switch_tab('tab-logs')", "4:Logs"),
        Binding("ctrl+r", "refresh_all", "Refresh"),
        Binding("q", "request_quit_key", "Quit"),
        Binding("ctrl+q", "request_quit", "Quit", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        detect_llm_fn: Callable[[], DetectedLLM] = detect_loaded_llm,
        unload_llm_fn: Callable[[Optional[DetectedLLM]], Tuple[bool, str]] = unload_detected_model,
        fetch_alerts_fn: Callable[[], List[Dict[str, Any]]] = services.get_latest_alerts_from_gmail,
        start_run_fn: Callable[[List[Dict[str, str]], int], Run] = services.start_paper_run,
        scan_pdfs_fn: Callable[[], Dict[str, Any]] = services.scan_for_downloaded_pdfs,
        list_failed_fn: Callable[[], List[Paper]] = _list_failed_and_skipped,
        open_url_fn: Callable[[str], None] = _open_in_browser,
        default_tree_dir: Optional[Path] = None,
        reconciled_count: int = 0,
    ) -> None:
        super().__init__()
        self._detect_llm_fn = detect_llm_fn
        self._unload_llm_fn = unload_llm_fn
        self._fetch_alerts_fn = fetch_alerts_fn
        self._start_run_fn = start_run_fn
        self._scan_pdfs_fn = scan_pdfs_fn
        self._list_failed_fn = list_failed_fn
        self._open_url_fn = open_url_fn
        self._reconciled_count = reconciled_count

        downloads = Path.home() / "Downloads"
        self._tree_dir = default_tree_dir or (downloads if downloads.is_dir() else Path.home())

        # Live runtime state
        self.detected_llm: DetectedLLM = DetectedLLM()
        self.active_run_id: Optional[int] = None
        self._exiting: bool = False
        self.exit_unload_message: Optional[str] = None

        # Sync Alerts state: flat ordered list of (row_key, alert_meta, link_dict)
        self._sync_alerts_count: int = 0
        self._sync_rows: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
        self._sync_selected: Set[str] = set()

        # Failed & Skipped state: ordered map of row_key -> Paper
        self._failed_rows: List[Tuple[str, Paper]] = []
        self._failed_selected: Set[str] = set()

    # ------------------------------------------------------------------
    # Layout composition & startup
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-bar"):
            yield Static("LLM: Probing...", id="llm-status")
            yield Static("Run: Idle", id="run-status")

        with TabbedContent(initial="tab-sync", id="main-tabs"):
            # Tab 1: Sync Alerts
            with TabPane("1 Sync Alerts", id="tab-sync"):
                with Horizontal(classes="toolbar"):
                    yield Button("Fetch (f)", id="btn-fetch-alerts", variant="primary", compact=True)
                    yield Button("Toggle", id="btn-sync-toggle", compact=True)
                    yield Button("All (a)", id="btn-sync-all", compact=True)
                    yield Button("None (n)", id="btn-sync-none", compact=True)
                    yield Button("New (u)", id="btn-sync-new", compact=True)
                    yield Button("Start Review", id="btn-sync-start", variant="success", compact=True)
                yield Static("Click 'Fetch (f)' to load Gmail Scholar alerts.", id="sync-summary", classes="toolbar-info")
                yield DataTable(id="sync-table", cursor_type="row")
                yield Static("Highlight a paper to inspect its URL and history match.", id="sync-detail", classes="detail-box")

            # Tab 2: Custom Review
            with TabPane("2 Custom Review", id="tab-custom"):
                with Horizontal(classes="toolbar"):
                    yield Button("~/Downloads", id="btn-tree-downloads", compact=True)
                    yield Button("Home ~", id="btn-tree-home", compact=True)
                    yield Button("Clear List", id="btn-custom-clear", compact=True)
                    yield Button("Start Custom Review", id="btn-custom-start", variant="success", compact=True)
                yield Static(
                    "Pick local PDFs on the left or paste URLs/paths on the right (relevance gate bypassed).",
                    classes="toolbar-info",
                )
                with Horizontal(id="custom-split"):
                    with Vertical(id="custom-left"):
                        yield PdfDirectoryTree(str(self._tree_dir), id="pdf-tree")
                    with Vertical(id="custom-right"):
                        yield TextArea("", id="custom-input")
                        yield Static("", id="custom-errors")

            # Tab 3: Failed & Skipped
            with TabPane("3 Failed & Skipped", id="tab-failed"):
                with Horizontal(classes="toolbar"):
                    yield Button("Refresh", id="btn-failed-refresh", compact=True)
                    yield Button("Toggle", id="btn-failed-toggle", compact=True)
                    yield Button("All", id="btn-failed-all", compact=True)
                    yield Button("None", id="btn-failed-none", compact=True)
                    yield Button("Retry (r)", id="btn-failed-retry", variant="success", compact=True)
                    yield Button("Scan Downloads (s)", id="btn-failed-scan", variant="primary", compact=True)
                    yield Button("Open URL/PDF (o)", id="btn-failed-open", compact=True)
                yield Static("", id="failed-summary", classes="toolbar-info")
                yield DataTable(id="failed-table", cursor_type="row")
                yield Static("Highlight a failed or skipped paper to inspect its full reason and URL.", id="failed-detail", classes="detail-box")

            # Tab 4: Run Logs
            with TabPane("4 Run Logs", id="tab-logs"):
                with Horizontal(classes="toolbar"):
                    yield Button("Clear Log", id="btn-logs-clear", compact=True)
                yield Static("No active review run.", id="logs-summary", classes="toolbar-info")
                yield RichLog(id="run-log", wrap=True, highlight=True, markup=False)

        yield Footer()

    def on_mount(self) -> None:
        """Initializes tables, checks LLM status asynchronously, and loads DB rows."""
        sync_table = self.query_one("#sync-table", DataTable)
        sync_table.add_column("Sel", key="sel", width=5)
        sync_table.add_column("Status", key="status", width=24)
        sync_table.add_column("Date", key="date", width=18)
        sync_table.add_column("Title", key="title")

        failed_table = self.query_one("#failed-table", DataTable)
        failed_table.add_column("Sel", key="sel", width=5)
        failed_table.add_column("Status", key="status", width=18)
        failed_table.add_column("PDF", key="pdf", width=7)
        failed_table.add_column("Date", key="date", width=16)
        failed_table.add_column("Title", key="title")
        failed_table.add_column("Reason", key="reason")

        if self._reconciled_count:
            self.notify(
                f"Marked {self._reconciled_count} stale 'running' run(s) from a prior crash as failed.",
                severity="warning",
            )

        self._refresh_failed_table()
        self._probe_llm_worker()

        # Re-attach if a run is already tracked in memory (e.g. reused session).
        existing = services.get_active_run()
        if existing and existing.id is not None:
            self._attach_to_run(existing.id)

    # ------------------------------------------------------------------
    # Global navigation & keyboard shortcuts
    # ------------------------------------------------------------------

    def action_switch_tab(self, tab_id: str) -> None:
        """Switches active TabPane (ignored while typing inside TextArea)."""
        if isinstance(self.focused, TextArea):
            return
        self.query_one("#main-tabs", TabbedContent).active = tab_id

    def action_refresh_all(self) -> None:
        """Re-probes external LLM server/model and reloads Failed & Skipped rows."""
        self._probe_llm_worker()
        self._refresh_failed_table()
        self.notify("Refreshed LLM status and failed/skipped list.")

    def on_key(self, event) -> None:
        """
        Context-sensitive single-key shortcuts for tables so typing inside
        the Custom Review TextArea is never intercepted.
        """
        if isinstance(self.focused, TextArea):
            return

        active_tab = self.query_one("#main-tabs", TabbedContent).active
        key = event.key

        if active_tab == "tab-sync":
            if key == "space":
                self._toggle_highlighted_sync_row()
                event.stop()
            elif key == "f":
                self._fetch_alerts_worker()
                event.stop()
            elif key == "a":
                self._set_sync_selection("all")
                event.stop()
            elif key == "n":
                self._set_sync_selection("none")
                event.stop()
            elif key == "u":
                self._set_sync_selection("new")
                event.stop()
        elif active_tab == "tab-failed":
            if key == "space":
                self._toggle_highlighted_failed_row()
                event.stop()
            elif key == "r":
                self._start_failed_retry()
                event.stop()
            elif key == "s":
                self._scan_downloads_worker()
                event.stop()
            elif key == "o":
                self._open_highlighted_failed_url()
                event.stop()

    # ------------------------------------------------------------------
    # External LLM detection & status bar
    # ------------------------------------------------------------------

    def _apply_detected_llm(self, detected: DetectedLLM) -> None:
        """Updates the persistent status bar with the latest LLM probe snapshot."""
        self.detected_llm = detected
        label = self.query_one("#llm-status", Static)
        label.update(detected.status_text())
        label.remove_class("online", "offline")
        label.add_class("online" if detected.online else "offline")

    @work(thread=True, exclusive=True, group="llm-probe")
    def _probe_llm_worker(self) -> None:
        detected = self._detect_llm_fn()
        self.call_from_thread(self._apply_detected_llm, detected)

    def _set_run_status(self, text: str, running: bool) -> None:
        """Updates the right-side run badge in the top status strip."""
        badge = self.query_one("#run-status", Static)
        badge.update(text)
        badge.remove_class("running")
        if running:
            badge.add_class("running")

    # ------------------------------------------------------------------
    # Tab 1: Sync Alerts
    # ------------------------------------------------------------------

    @on(Button.Pressed, "#btn-fetch-alerts")
    def _on_fetch_alerts_btn(self) -> None:
        self._fetch_alerts_worker()

    @work(thread=True, exclusive=True, group="fetch-alerts")
    def _fetch_alerts_worker(self) -> None:
        self.call_from_thread(self._set_sync_summary, "Fetching Gmail Scholar alerts...")
        try:
            alerts = self._fetch_alerts_fn()
        except Exception as exc:
            self.call_from_thread(self._set_sync_summary, f"Fetch failed: {exc}")
            self.call_from_thread(self.notify, f"Gmail fetch failed: {exc}", severity="error")
            return
        self.call_from_thread(self._populate_sync_table, alerts)

    def _set_sync_summary(self, text: str) -> None:
        self.query_one("#sync-summary", Static).update(text)

    def _populate_sync_table(self, alerts: List[Dict[str, Any]]) -> None:
        """
        Populates the Sync Alerts DataTable with all rows UNTICKED by default
        while keeping Decision 19 history match badges visible.
        """
        table = self.query_one("#sync-table", DataTable)
        table.clear()
        self._sync_rows.clear()
        self._sync_selected.clear()
        self._sync_alerts_count = len(alerts)

        idx = 0
        for alert in alerts:
            date_str = str(alert.get("date", ""))[:18]
            for link in alert.get("links", []):
                row_key = f"sync-{idx}"
                idx += 1
                self._sync_rows.append((row_key, alert, link))
                table.add_row(
                    "[ ]",
                    _format_match_badge(link),
                    date_str,
                    link.get("title", "(Untitled)"),
                    key=row_key,
                )

        self._update_sync_summary()
        if idx == 0:
            self.notify("No Scholar alert links found.")
        else:
            self.notify(f"Loaded {idx} paper links from {len(alerts)} alert emails (all unticked).")

    def _update_sync_summary(self) -> None:
        total = len(self._sync_rows)
        selected = len(self._sync_selected)
        self._set_sync_summary(
            f"Emails: {self._sync_alerts_count} | Papers: {total} | Selected: {selected} (Space toggles)"
        )

    def _toggle_sync_key(self, row_key: str) -> None:
        table = self.query_one("#sync-table", DataTable)
        if row_key in self._sync_selected:
            self._sync_selected.remove(row_key)
            table.update_cell(row_key, "sel", "[ ]")
        else:
            self._sync_selected.add(row_key)
            table.update_cell(row_key, "sel", "[✓]")
        self._update_sync_summary()

    def _toggle_highlighted_sync_row(self) -> None:
        table = self.query_one("#sync-table", DataTable)
        if not self._sync_rows or table.cursor_row < 0 or table.cursor_row >= len(self._sync_rows):
            return
        row_key = self._sync_rows[table.cursor_row][0]
        self._toggle_sync_key(row_key)

    def _set_sync_selection(self, mode: str) -> None:
        """Bulk-updates sync checkboxes: 'all', 'none', or 'new' (unreviewed only)."""
        table = self.query_one("#sync-table", DataTable)
        self._sync_selected.clear()
        for row_key, _alert, link in self._sync_rows:
            select_row = (
                mode == "all"
                or (mode == "new" and not link.get("previous_status"))
            )
            if select_row:
                self._sync_selected.add(row_key)
                table.update_cell(row_key, "sel", "[✓]")
            else:
                table.update_cell(row_key, "sel", "[ ]")
        self._update_sync_summary()

    @on(DataTable.RowSelected, "#sync-table")
    def _on_sync_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is not None:
            self._toggle_sync_key(str(event.row_key.value))

    @on(DataTable.RowHighlighted, "#sync-table")
    def _on_sync_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row < 0 or event.cursor_row >= len(self._sync_rows):
            return
        _row_key, alert, link = self._sync_rows[event.cursor_row]
        lines = [
            f"Title: {link.get('title', '')}",
            f"URL:   {link.get('url', '')}",
        ]
        if link.get("matched_title"):
            lines.append(f"Matched DB title: {link['matched_title']} (Alert: {alert.get('subject', '')})")
        else:
            lines.append(f"Alert: {alert.get('subject', '')}")
        self.query_one("#sync-detail", Static).update("\n".join(lines))

    @on(Button.Pressed, "#btn-sync-toggle")
    def _on_sync_toggle_btn(self) -> None:
        self._toggle_highlighted_sync_row()

    @on(Button.Pressed, "#btn-sync-all")
    def _on_sync_all_btn(self) -> None:
        self._set_sync_selection("all")

    @on(Button.Pressed, "#btn-sync-none")
    def _on_sync_none_btn(self) -> None:
        self._set_sync_selection("none")

    @on(Button.Pressed, "#btn-sync-new")
    def _on_sync_new_btn(self) -> None:
        self._set_sync_selection("new")

    @on(Button.Pressed, "#btn-sync-start")
    def _on_sync_start_btn(self) -> None:
        if not self._sync_selected:
            self.notify("Select at least one paper first (Space or click a row).", severity="warning")
            return
        papers: List[Dict[str, str]] = []
        for row_key, _alert, link in self._sync_rows:
            if row_key not in self._sync_selected:
                continue
            item: Dict[str, str] = {
                "title": link.get("title", ""),
                "url": link.get("url", ""),
            }
            # Re-ticking a previously skipped paper explicitly overrides the relevance gate;
            # new and previously failed papers still pass through the relevance gate as usual.
            if link.get("previous_status") == "skipped":
                item["force"] = "true"
            papers.append(item)
        self._launch_review_batch(papers, emails_fetched=self._sync_alerts_count)

    # ------------------------------------------------------------------
    # Tab 2: Custom Review (Local PDF paths & URLs)
    # ------------------------------------------------------------------

    @on(Button.Pressed, "#btn-tree-downloads")
    def _on_tree_downloads(self) -> None:
        downloads = Path.home() / "Downloads"
        if downloads.is_dir():
            self.query_one("#pdf-tree", PdfDirectoryTree).path = downloads

    @on(Button.Pressed, "#btn-tree-home")
    def _on_tree_home(self) -> None:
        self.query_one("#pdf-tree", PdfDirectoryTree).path = Path.home()

    @on(DirectoryTree.FileSelected, "#pdf-tree")
    def _on_pdf_tree_selected(self, event: DirectoryTree.FileSelected) -> None:
        """Appends the chosen local PDF path to the Custom Review input box."""
        path_str = str(event.path.resolve())
        editor = self.query_one("#custom-input", TextArea)
        existing_lines = [ln.strip() for ln in editor.text.splitlines() if ln.strip()]
        if path_str in existing_lines:
            self.notify(f"Already queued: {event.path.name}")
            return
        prefix = "\n" if editor.text and not editor.text.endswith("\n") else ""
        editor.text = f"{editor.text}{prefix}{path_str}\n"
        self.notify(f"Added local PDF: {event.path.name}")

    @on(Button.Pressed, "#btn-custom-clear")
    def _on_custom_clear(self) -> None:
        self.query_one("#custom-input", TextArea).text = ""
        err_box = self.query_one("#custom-errors", Static)
        err_box.update("")
        err_box.remove_class("visible")

    @on(Button.Pressed, "#btn-custom-start")
    def _on_custom_start(self) -> None:
        raw_text = self.query_one("#custom-input", TextArea).text
        parsed = parse_custom_inputs(raw_text)
        err_box = self.query_one("#custom-errors", Static)

        if parsed.errors:
            err_box.update("\n".join(parsed.errors))
            err_box.add_class("visible")
            self.notify(f"{len(parsed.errors)} invalid input line(s) — fix before starting.", severity="error")
            return

        err_box.update("")
        err_box.remove_class("visible")

        if not parsed.papers:
            self.notify("Enter at least one URL or select a local PDF first.", severity="warning")
            return

        self._launch_review_batch(parsed.papers, emails_fetched=0)

    # ------------------------------------------------------------------
    # Tab 3: Failed & Skipped
    # ------------------------------------------------------------------

    def _refresh_failed_table(self) -> None:
        """Reloads failed & skipped papers from SQLite into the table."""
        papers = self._list_failed_fn()
        table = self.query_one("#failed-table", DataTable)
        table.clear()
        self._failed_rows.clear()
        self._failed_selected.clear()

        for paper in papers:
            row_key = f"failed-{paper.id}"
            self._failed_rows.append((row_key, paper))
            if paper.status == "skipped":
                score = f" ({paper.relevance_rating:.1f}/5)" if paper.relevance_rating is not None else ""
                status_str = f"SKIPPED{score}"
            else:
                status_str = "FAILED"
            has_local_pdf = "Local" if paper_store.pdf_for(paper.url) else "—"
            date_str = paper.date_processed.strftime("%Y-%m-%d %H:%M") if paper.date_processed else ""
            reason = (paper.skip_reason or "").replace("\n", " ")
            table.add_row(
                "[ ]",
                status_str,
                has_local_pdf,
                date_str,
                paper.title,
                reason[:80],
                key=row_key,
            )

        self._update_failed_summary()

    def _update_failed_summary(self) -> None:
        total = len(self._failed_rows)
        selected = len(self._failed_selected)
        self.query_one("#failed-summary", Static).update(
            f"Items: {total} | Selected: {selected}"
        )

    def _toggle_failed_key(self, row_key: str) -> None:
        table = self.query_one("#failed-table", DataTable)
        if row_key in self._failed_selected:
            self._failed_selected.remove(row_key)
            table.update_cell(row_key, "sel", "[ ]")
        else:
            self._failed_selected.add(row_key)
            table.update_cell(row_key, "sel", "[✓]")
        self._update_failed_summary()

    def _toggle_highlighted_failed_row(self) -> None:
        table = self.query_one("#failed-table", DataTable)
        if not self._failed_rows or table.cursor_row < 0 or table.cursor_row >= len(self._failed_rows):
            return
        row_key = self._failed_rows[table.cursor_row][0]
        self._toggle_failed_key(row_key)

    def _get_highlighted_failed_paper(self) -> Optional[Paper]:
        table = self.query_one("#failed-table", DataTable)
        if not self._failed_rows or table.cursor_row < 0 or table.cursor_row >= len(self._failed_rows):
            return None
        return self._failed_rows[table.cursor_row][1]

    @on(DataTable.RowSelected, "#failed-table")
    def _on_failed_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is not None:
            self._toggle_failed_key(str(event.row_key.value))

    @on(DataTable.RowHighlighted, "#failed-table")
    def _on_failed_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row < 0 or event.cursor_row >= len(self._failed_rows):
            return
        _row_key, paper = self._failed_rows[event.cursor_row]
        open_url = openable_url_for_paper(paper.url)
        lines = [
            f"Title:  {paper.title}",
            f"URL:    {paper.url}" + (f"  (PDF link: {open_url})" if open_url != paper.url else ""),
            f"Reason: {paper.skip_reason or 'No reason recorded.'}",
        ]
        self.query_one("#failed-detail", Static).update("\n".join(lines))

    @on(Button.Pressed, "#btn-failed-refresh")
    def _on_failed_refresh_btn(self) -> None:
        self._refresh_failed_table()

    @on(Button.Pressed, "#btn-failed-toggle")
    def _on_failed_toggle_btn(self) -> None:
        self._toggle_highlighted_failed_row()

    @on(Button.Pressed, "#btn-failed-all")
    def _on_failed_all_btn(self) -> None:
        table = self.query_one("#failed-table", DataTable)
        self._failed_selected = {rk for rk, _ in self._failed_rows}
        for rk, _ in self._failed_rows:
            table.update_cell(rk, "sel", "[✓]")
        self._update_failed_summary()

    @on(Button.Pressed, "#btn-failed-none")
    def _on_failed_none_btn(self) -> None:
        table = self.query_one("#failed-table", DataTable)
        self._failed_selected.clear()
        for rk, _ in self._failed_rows:
            table.update_cell(rk, "sel", "[ ]")
        self._update_failed_summary()

    @on(Button.Pressed, "#btn-failed-retry")
    def _on_failed_retry_btn(self) -> None:
        self._start_failed_retry()

    def _start_failed_retry(self) -> None:
        """Starts a forced review run for ticked rows, or the highlighted row if none ticked."""
        chosen: List[Paper] = [p for rk, p in self._failed_rows if rk in self._failed_selected]
        if not chosen:
            highlighted = self._get_highlighted_failed_paper()
            if highlighted is not None:
                chosen = [highlighted]
        if not chosen:
            self.notify("No failed or skipped paper selected.", severity="warning")
            return
        payload = [{"title": p.title, "url": p.url, "force": "true"} for p in chosen]
        self._launch_review_batch(payload, emails_fetched=0)

    @on(Button.Pressed, "#btn-failed-scan")
    def _on_failed_scan_btn(self) -> None:
        self._scan_downloads_worker()

    @work(thread=True, exclusive=True, group="scan-pdfs")
    def _scan_downloads_worker(self) -> None:
        """Scans ~/Downloads for user-downloaded PDFs matching failed paper DOIs (0020)."""
        self.call_from_thread(self.notify, "Scanning Downloads for PDFs matching failed papers...")
        try:
            res = self._scan_pdfs_fn()
        except Exception as exc:
            self.call_from_thread(self.notify, f"Scan failed: {exc}", severity="error")
            return

        matches = res.get("matches") or []
        scanned = res.get("scanned_pdfs", 0)
        self.call_from_thread(self._refresh_failed_table)

        if not matches:
            self.call_from_thread(
                self.notify,
                f"Scanned {scanned} PDF(s) in {res.get('directory', 'Downloads')}: no new DOI matches.",
            )
            return

        self.call_from_thread(
            self.notify,
            f"Matched {len(matches)} PDF(s) out of {scanned} scanned — starting forced review.",
        )
        payload = [{"title": m["title"], "url": m["url"], "force": "true"} for m in matches]
        self.call_from_thread(self._launch_review_batch, payload, 0)

    @on(Button.Pressed, "#btn-failed-open")
    def _on_failed_open_btn(self) -> None:
        self._open_highlighted_failed_url()

    def _open_highlighted_failed_url(self) -> None:
        paper = self._get_highlighted_failed_paper()
        if not paper or not paper.url:
            self.notify("Highlight a paper first.", severity="warning")
            return
        target = openable_url_for_paper(paper.url)
        try:
            self._open_url_fn(target)
            self.notify(f"Opened in browser: {target}")
        except Exception as exc:
            self.notify(f"Could not open URL: {exc}", severity="error")

    # ------------------------------------------------------------------
    # Stdout/stderr bridge for background LogCapture threads
    # ------------------------------------------------------------------

    def _print(self, text: str, stderr: bool = False) -> None:
        """
        Textual redirects `sys.stdout` / `sys.stderr` to its own `_PrintCapture`
        while running, which bypasses `backend.services._stdout_router`. Forward
        prints from threads registered with `LogCapture` back to their run log
        queue so live `[Triage]` / `[Slot N]` logs stream into Tab 4.
        """
        if services.route_thread_output(text, stderr=stderr):
            return
        super()._print(text, stderr=stderr)

    def _flush(self, stderr: bool = False) -> None:
        if services.flush_thread_output(stderr=stderr):
            return
        super()._flush(stderr=stderr)

    # ------------------------------------------------------------------
    # Batch Run Execution & Tab 4: Run Logs
    # ------------------------------------------------------------------

    @on(Button.Pressed, "#btn-logs-clear")
    def _on_logs_clear(self) -> None:
        self.query_one("#run-log", RichLog).clear()

    def _launch_review_batch(self, papers: List[Dict[str, str]], emails_fetched: int = 0) -> None:
        """
        Ensures an external LLM is detected, then starts a batch review via
        `backend.services.start_paper_run` and streams logs into Tab 4.
        """
        if self.active_run_id is not None:
            self.notify(
                f"Run #{self.active_run_id} is already in progress. Wait for it to finish.",
                severity="warning",
            )
            self.query_one("#main-tabs", TabbedContent).active = "tab-logs"
            return
        self._verify_llm_and_start_worker(papers, emails_fetched)

    @work(thread=True, exclusive=True, group="start-run")
    def _verify_llm_and_start_worker(self, papers: List[Dict[str, str]], emails_fetched: int) -> None:
        """
        Re-probes the external LLM server right before starting a batch so models
        loaded or swapped after startup are always picked up automatically.
        """
        detected = self._detect_llm_fn()
        self.call_from_thread(self._apply_detected_llm, detected)
        if not detected.online:
            self.call_from_thread(
                self.notify,
                "No loaded LLM detected. Start oMLX or LM Studio and load a model first.",
                severity="error",
            )
            return

        try:
            run = self._start_run_fn(papers, emails_fetched)
        except Exception as exc:
            self.call_from_thread(self.notify, f"Failed to start run: {exc}", severity="error")
            return

        if run and run.id is not None:
            self.call_from_thread(self._attach_to_run, run.id)

    def _attach_to_run(self, run_id: int) -> None:
        """Switches to the Run Logs tab and begins streaming `active_logs[run_id]`."""
        self.active_run_id = run_id
        self._set_run_status(f"Run #{run_id}: Running...", running=True)
        self.query_one("#logs-summary", Static).update(f"Streaming live output for Run #{run_id}...")
        self.query_one("#main-tabs", TabbedContent).active = "tab-logs"
        # Move focus onto the log viewer so the previously clicked button in
        # another tab cannot pull focus (and the active tab) back, and so the
        # user can immediately scroll logs with arrow/page keys.
        self.query_one("#run-log", RichLog).focus()
        self._tail_run_logs_worker(run_id)

    @work(thread=True, exclusive=False, group="tail-logs")
    def _tail_run_logs_worker(self, run_id: int) -> None:
        """
        Drains log chunks from `backend.services.active_logs[run_id]` until the
        worker thread pushes the `None` sentinel, buffering partial writes into
        complete lines for clean display in `RichLog`.
        """
        log_queue = services.active_logs.get(run_id)
        if log_queue is None:
            self.call_from_thread(self._on_run_finished, run_id)
            return

        line_buf = ""
        while not self._exiting:
            try:
                chunk = log_queue.get(timeout=0.25)
            except queue.Empty:
                continue

            if chunk is None:
                if line_buf:
                    self.call_from_thread(self._append_log_line, line_buf)
                    line_buf = ""
                break

            line_buf += str(chunk)
            while "\n" in line_buf:
                line, line_buf = line_buf.split("\n", 1)
                self.call_from_thread(self._append_log_line, line)

        if not self._exiting:
            self.call_from_thread(self._on_run_finished, run_id)

    def _append_log_line(self, line: str) -> None:
        self.query_one("#run-log", RichLog).write(line)

    def _on_run_finished(self, run_id: int) -> None:
        """Cleans up run state, refreshes Failed & Skipped, and notifies with summary."""
        if self.active_run_id == run_id:
            self.active_run_id = None
        services.active_logs.pop(run_id, None)

        run_row = _get_run_summary(run_id)
        if run_row is not None:
            summary = (
                f"Run #{run_id} {run_row.status}: "
                f"{run_row.papers_processed} succeeded, {run_row.papers_failed} failed"
            )
        else:
            summary = f"Run #{run_id} finished."

        self._set_run_status("Run: Idle", running=False)
        self.query_one("#logs-summary", Static).update(summary)
        self._refresh_failed_table()
        self.notify(summary)

    # ------------------------------------------------------------------
    # Quit flow: active-run confirm + automatic model unload
    # ------------------------------------------------------------------

    def action_request_quit_key(self) -> None:
        """Plain `q` shortcut: ignored while typing inside the Custom Review TextArea."""
        if isinstance(self.focused, TextArea):
            return
        self.action_request_quit()

    def action_request_quit(self) -> None:
        """Starts the safe quit flow (confirm if running, then unload model)."""
        if self._exiting:
            return

        if self.active_run_id is not None:
            run_id = self.active_run_id
            self.push_screen(
                ConfirmQuitModal(run_id),
                callback=self._handle_quit_confirmation,
            )
        else:
            self._begin_unload_and_exit(interrupt_run=False)

    async def action_quit(self) -> None:
        """Overrides Textual's default quit so Ctrl+C/quit still unloads the model."""
        if self._exiting:
            await super().action_quit()
            return
        if self.active_run_id is not None:
            self.push_screen(
                ConfirmQuitModal(self.active_run_id),
                callback=self._handle_quit_confirmation,
            )
        else:
            self._begin_unload_and_exit(interrupt_run=False)

    def _handle_quit_confirmation(self, confirmed: Optional[bool]) -> None:
        if confirmed:
            self._begin_unload_and_exit(interrupt_run=True)

    def _begin_unload_and_exit(self, *, interrupt_run: bool) -> None:
        """Shows a brief unloading modal and unloads the resident model on a worker thread."""
        if self._exiting:
            return
        self._exiting = True
        msg = (
            "Interrupting active run and unloading LLM model..."
            if interrupt_run
            else "Checking and unloading active LLM model..."
        )
        self.push_screen(UnloadingModal(msg))
        self._unload_and_exit_worker(interrupt_run)

    @work(thread=True, exclusive=True, group="exit-unload")
    def _unload_and_exit_worker(self, interrupt_run: bool) -> None:
        if interrupt_run:
            services.mark_active_run_interrupted()
        _ok, message = self._unload_llm_fn(self.detected_llm)
        self.exit_unload_message = message
        self.call_from_thread(self.exit, message)
