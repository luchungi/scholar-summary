"""
Headless Textual integration tests for `tui.app.ScholarTUI`.

Uses Textual's built-in `app.run_test()` pilot with mocked backend callbacks so
every tab, keyboard shortcut, log streaming loop, and exit-time model unload
path is verified deterministically without network, Gmail, or LLM calls.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import queue
import sys
import threading
import time

import fitz
from textual.widgets import DataTable, RichLog, Static, TabbedContent, TextArea

from backend import services
from backend.models import Paper, Run
from tui.app import ConfirmQuitModal, ScholarTUI
from tui.llm_detector import DetectedLLM


ONLINE_LLM = DetectedLLM(
    framework="omlx",
    model_key="Qwen3.8-27B-MLX-8bit",
    thinking=True,
    thinking_source="override",
    temperature=0.6,
    temperature_source="creator",
)


def _make_pdf(path: Path) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Sample paper text")
    doc.save(str(path))
    doc.close()
    return path


def test_tui_launches_offline_and_unloads_on_quit(tmp_path):
    unload_calls = []

    def fake_unload(detected):
        unload_calls.append(detected)
        return True, "No model loaded; skipped unload."

    app = ScholarTUI(
        detect_llm_fn=lambda: DetectedLLM(),
        unload_llm_fn=fake_unload,
        list_failed_fn=lambda: [],
        default_tree_dir=tmp_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            status_text = str(app.query_one("#llm-status", Static).render())
            assert "Offline" in status_text
            await pilot.press("q")
            await pilot.pause(0.3)

    asyncio.run(scenario())
    assert len(unload_calls) == 1
    assert app.exit_unload_message == "No model loaded; skipped unload."


def test_sync_alerts_start_unticked_and_force_only_reticked_skipped(tmp_path):
    started_batches = []

    sample_alerts = [
        {
            "subject": "Scholar Alert",
            "date": "2026-12-06",
            "links": [
                {"title": "Brand New Paper", "url": "https://arxiv.org/abs/2612.00001"},
                {
                    "title": "Previously Skipped Paper",
                    "url": "https://arxiv.org/abs/2612.00002",
                    "previous_status": "skipped",
                    "match_type": "id",
                },
                {
                    "title": "Previously Failed Paper",
                    "url": "https://arxiv.org/abs/2612.00003",
                    "previous_status": "failed",
                    "match_type": "url",
                },
            ],
        }
    ]

    def fake_start_run(papers, emails_fetched):
        started_batches.append((papers, emails_fetched))
        q: queue.Queue = queue.Queue()
        q.put("[+] Fake run log line\n")
        q.put(None)
        services.active_logs[901] = q
        return Run(id=901, status="running", emails_fetched=emails_fetched)

    app = ScholarTUI(
        detect_llm_fn=lambda: ONLINE_LLM,
        unload_llm_fn=lambda d: (True, "Unloaded."),
        fetch_alerts_fn=lambda: sample_alerts,
        start_run_fn=fake_start_run,
        list_failed_fn=lambda: [],
        default_tree_dir=tmp_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            # Trigger manual Gmail fetch
            await pilot.click("#btn-fetch-alerts")
            await pilot.pause(0.3)

            table = app.query_one("#sync-table", DataTable)
            assert table.row_count == 3
            # Critical: all alerts start unticked by default
            assert len(app._sync_selected) == 0

            # Tick row 0 (New) and row 1 (Skipped)
            app._toggle_sync_key("sync-0")
            app._toggle_sync_key("sync-1")
            assert app._sync_selected == {"sync-0", "sync-1"}

            await pilot.click("#btn-sync-start")
            await pilot.pause(0.4)

            # Should switch to Run Logs tab and stream log lines
            assert app.query_one("#main-tabs", TabbedContent).active == "tab-logs"
            log_widget = app.query_one("#run-log", RichLog)
            assert any("Fake run log line" in line.text for line in log_widget.lines)

    asyncio.run(scenario())

    assert len(started_batches) == 1
    papers, emails_fetched = started_batches[0]
    assert emails_fetched == 1
    assert papers == [
        {"title": "Brand New Paper", "url": "https://arxiv.org/abs/2612.00001"},
        {"title": "Previously Skipped Paper", "url": "https://arxiv.org/abs/2612.00002", "force": "true"},
    ]


def test_custom_review_submits_local_pdf_and_url_with_force_and_rejects_bad_paths(tmp_path):
    pdf_file = _make_pdf(tmp_path / "local_paper.pdf")
    started_batches = []

    def fake_start_run(papers, emails_fetched):
        started_batches.append(papers)
        q: queue.Queue = queue.Queue()
        q.put(None)
        services.active_logs[902] = q
        return Run(id=902, status="running", emails_fetched=0)

    app = ScholarTUI(
        detect_llm_fn=lambda: ONLINE_LLM,
        unload_llm_fn=lambda d: (True, "Unloaded."),
        start_run_fn=fake_start_run,
        list_failed_fn=lambda: [],
        default_tree_dir=tmp_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            app.action_switch_tab("tab-custom")
            await pilot.pause(0.1)

            editor = app.query_one("#custom-input", TextArea)
            # First test invalid path rejection
            editor.text = str(tmp_path / "nonexistent.pdf")
            await pilot.click("#btn-custom-start")
            await pilot.pause(0.2)
            assert len(started_batches) == 0
            assert app.query_one("#custom-errors", Static).has_class("visible")

            # Now submit valid local PDF + URL
            editor.text = f"{pdf_file}\nhttps://arxiv.org/abs/2612.99999\n"
            await pilot.click("#btn-custom-start")
            await pilot.pause(0.4)

    asyncio.run(scenario())

    assert len(started_batches) == 1
    assert started_batches[0] == [
        {"title": "", "url": f"file://{pdf_file.resolve()}", "force": "true"},
        {"title": "", "url": "https://arxiv.org/abs/2612.99999", "force": "true"},
    ]
    assert pdf_file.exists()


def test_failed_tab_retry_and_scan_downloads(tmp_path):
    started_batches = []

    failed_papers = [
        Paper(
            id=10,
            title="Blocked ACM Paper",
            url="https://dl.acm.org/doi/10.1145/1234567.1234568",
            status="failed",
            date_processed=datetime(2026, 12, 5, 10, 0),
            skip_reason="Cloudflare challenge",
        ),
        Paper(
            id=11,
            title="Low Relevance Paper",
            url="https://arxiv.org/abs/2612.11111",
            status="skipped",
            date_processed=datetime(2026, 12, 5, 9, 0),
            relevance_rating=1.5,
            skip_reason="Off-topic",
        ),
    ]

    def fake_scan():
        return {
            "directory": str(tmp_path),
            "scanned_pdfs": 3,
            "matches": [{"title": "Blocked ACM Paper", "url": failed_papers[0].url}],
        }

    def fake_start_run(papers, emails_fetched):
        started_batches.append(papers)
        q: queue.Queue = queue.Queue()
        q.put(None)
        services.active_logs[903] = q
        return Run(id=903, status="running", emails_fetched=0)

    app = ScholarTUI(
        detect_llm_fn=lambda: ONLINE_LLM,
        unload_llm_fn=lambda d: (True, "Unloaded."),
        scan_pdfs_fn=fake_scan,
        start_run_fn=fake_start_run,
        list_failed_fn=lambda: failed_papers,
        default_tree_dir=tmp_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            app.action_switch_tab("tab-failed")
            await pilot.pause(0.1)

            table = app.query_one("#failed-table", DataTable)
            assert table.row_count == 2

            # Scan Downloads should match and trigger a forced run
            await pilot.click("#btn-failed-scan")
            await pilot.pause(0.5)

    asyncio.run(scenario())

    assert len(started_batches) == 1
    assert started_batches[0] == [
        {
            "title": "Blocked ACM Paper",
            "url": "https://dl.acm.org/doi/10.1145/1234567.1234568",
            "force": "true",
        }
    ]


def test_quit_during_active_run_confirms_interrupts_and_unloads(tmp_path, monkeypatch):
    interrupted = []
    unloaded = []

    monkeypatch.setattr(
        services,
        "mark_active_run_interrupted",
        lambda: interrupted.append(True) or 904,
    )

    def fake_unload(detected):
        unloaded.append(detected)
        return True, "Unloaded Qwen3.8-27B-MLX-8bit from oMLX."

    # Keep a queue open (no None sentinel) so the run stays active during quit test.
    services.active_logs[904] = queue.Queue()

    app = ScholarTUI(
        detect_llm_fn=lambda: ONLINE_LLM,
        unload_llm_fn=fake_unload,
        list_failed_fn=lambda: [],
        default_tree_dir=tmp_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            app._attach_to_run(904)
            await pilot.pause(0.1)

            # Press q while run #904 is active -> should open ConfirmQuitModal
            await pilot.press("q")
            await pilot.pause(0.2)
            assert isinstance(app.screen, ConfirmQuitModal)

            # Cancel first: should stay open and not interrupt/unload
            await pilot.click("#btn-cancel-quit")
            await pilot.pause(0.2)
            assert interrupted == []
            assert unloaded == []

            # Press q again and confirm
            await pilot.press("q")
            await pilot.pause(0.2)
            await pilot.click("#btn-confirm-quit")
            await pilot.pause(0.4)

    try:
        asyncio.run(scenario())
    finally:
        services.active_logs.pop(904, None)

    assert interrupted == [True]
    assert len(unloaded) == 1
    assert "Unloaded Qwen3.8-27B-MLX-8bit" in (app.exit_unload_message or "")


def test_live_logs_capture_real_background_thread_prints_inside_textual(tmp_path):
    """
    Regression test: Textual redirects sys.stdout/sys.stderr to _PrintCapture
    while running, which used to swallow print() calls from LogCapture threads
    and leave Tab 4 (Run Logs) completely empty during real runs.
    """
    def real_threaded_start_run(papers, emails_fetched):
        q: queue.Queue = queue.Queue()
        services.active_logs[905] = q

        def worker():
            try:
                # Slight delay ensures Textual's stdout redirection is active
                time.sleep(0.05)
                with services.LogCapture(q):
                    print("[+] Starting paper processing run 905")
                    print("[Triage 1/1: DeltaNet-2] Fetching paper text...")
                    print("[Slot 1: DeltaNet-2] (~24000 tokens) Waiting for prefill lock...")
                    print("[Slot 1: DeltaNet-2] [+] Prefill completed; first token received.")
                    sys.stderr.write("[Slot 1: DeltaNet-2] stderr diagnostic\n")
            finally:
                q.put(None)

        threading.Thread(target=worker, daemon=True).start()
        return Run(id=905, status="running", emails_fetched=emails_fetched)

    app = ScholarTUI(
        detect_llm_fn=lambda: ONLINE_LLM,
        unload_llm_fn=lambda d: (True, "Unloaded."),
        start_run_fn=real_threaded_start_run,
        list_failed_fn=lambda: [],
        default_tree_dir=tmp_path,
    )

    captured_lines = []

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            app.action_switch_tab("tab-custom")
            await pilot.pause(0.1)

            editor = app.query_one("#custom-input", TextArea)
            editor.text = "https://arxiv.org/abs/2605.22791\n"
            await pilot.click("#btn-custom-start")
            await pilot.pause(0.6)

            assert app.query_one("#main-tabs", TabbedContent).active == "tab-logs"
            log_widget = app.query_one("#run-log", RichLog)
            captured_lines.extend(line.text for line in log_widget.lines)

    try:
        asyncio.run(scenario())
    finally:
        services.active_logs.pop(905, None)

    joined = "\n".join(captured_lines)
    assert "[+] Starting paper processing run 905" in joined
    assert "[Triage 1/1: DeltaNet-2] Fetching paper text..." in joined
    assert "[Slot 1: DeltaNet-2] (~24000 tokens) Waiting for prefill lock..." in joined
    assert "[Slot 1: DeltaNet-2] [+] Prefill completed; first token received." in joined
    assert "[Slot 1: DeltaNet-2] stderr diagnostic" in joined
