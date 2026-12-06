"""
Unit tests for TUI backend support:
- _ThreadLogRouter TTY proxying (for Textual compatibility)
- reconcile_stale_runs() (T-017)
- non-destructive `file://` PDF retrieval in paper_retriever
- custom URL/local-path input parser & ACM link rewriter (tui.inputs)
- external LLM auto-detection & exit-time model unloading (tui.llm_detector)
"""
from __future__ import annotations

import io
from pathlib import Path
import queue
import threading

import fitz  # PyMuPDF
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend import services
from backend.framework_manager import FrameworkManager
from backend.models import Run
import config
import model_settings
import paper_retriever
from tui.inputs import openable_url_for_paper, parse_custom_inputs, strip_shell_path
from tui.llm_detector import DetectedLLM, detect_loaded_llm, probe_order, unload_detected_model


def _make_sample_pdf(path: Path, text: str = "Stochastic Portfolio Theory and Rough Volatility") -> Path:
    """Creates a minimal valid PDF on disk using PyMuPDF."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()
    return path


# ---------------------------------------------------------------------------
# _ThreadLogRouter TTY proxy
# ---------------------------------------------------------------------------


class _FakeTTY(io.StringIO):
    encoding = "utf-8"
    errors = "strict"

    def isatty(self):
        return True

    def fileno(self):
        return 42


def test_thread_log_router_proxies_tty_methods_and_isolates_threads():
    tty = _FakeTTY()
    router = services._ThreadLogRouter(tty)

    assert router.isatty() is True
    assert router.fileno() == 42
    assert router.encoding == "utf-8"
    assert router.errors == "strict"

    # Unregistered thread writes through to the fallback TTY
    router.write("main-line\n")
    assert tty.getvalue() == "main-line\n"

    # Registered worker thread writes only to its own queue
    q: queue.Queue = queue.Queue()

    def worker():
        router.register(q)
        try:
            router.write("worker-line\n")
        finally:
            router.unregister()

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    assert q.get_nowait() == "worker-line\n"
    assert tty.getvalue() == "main-line\n"


# ---------------------------------------------------------------------------
# reconcile_stale_runs (T-017)
# ---------------------------------------------------------------------------


def test_reconcile_stale_runs_marks_orphan_running_rows_failed(monkeypatch):
    test_engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr(services, "engine", test_engine)
    monkeypatch.setattr(services, "_active_run_id", None)

    with Session(test_engine) as session:
        r_stale = Run(status="running", emails_fetched=2)
        r_active = Run(status="running", emails_fetched=1)
        r_done = Run(status="completed", emails_fetched=3)
        session.add_all([r_stale, r_active, r_done])
        session.commit()
        session.refresh(r_stale)
        session.refresh(r_active)
        session.refresh(r_done)
        stale_id, active_id, done_id = r_stale.id, r_active.id, r_done.id

    # Mark r_active as actively tracked in memory so only r_stale is reconciled.
    monkeypatch.setattr(services, "_active_run_id", active_id)
    count = services.reconcile_stale_runs()
    assert count == 1

    with Session(test_engine) as session:
        assert session.get(Run, stale_id).status == "failed"
        assert session.get(Run, active_id).status == "running"
        assert session.get(Run, done_id).status == "completed"


# ---------------------------------------------------------------------------
# Non-destructive file:// PDF retrieval
# ---------------------------------------------------------------------------


def test_retrieve_paper_file_url_reads_pdf_without_deleting_it(tmp_path):
    pdf_path = _make_sample_pdf(tmp_path / "my paper (2026).pdf", "Exact Rough Heston Calibration\n" * 20)
    result = paper_retriever.retrieve_paper(f"file://{pdf_path}")

    assert result["coverage"] == "full"
    assert result["source"] == "pdf"
    assert result["user_pdf"] == "my paper (2026).pdf"
    assert "Rough Heston" in result["text"]
    # Critical: the user's original PDF on disk must remain untouched.
    assert pdf_path.exists()


def test_retrieve_paper_file_url_missing_or_empty(tmp_path):
    missing = paper_retriever.retrieve_paper(f"file://{tmp_path / 'does_not_exist.pdf'}")
    assert missing["coverage"] == "failed"
    assert "not found" in missing["reason"].lower()

    empty_pdf = tmp_path / "blank.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(str(empty_pdf))
    doc.close()

    blank_res = paper_retriever.retrieve_paper(f"file://{empty_pdf}")
    assert blank_res["coverage"] == "failed"
    assert "no extractable text" in blank_res["reason"].lower()
    assert empty_pdf.exists()


# ---------------------------------------------------------------------------
# tui.inputs
# ---------------------------------------------------------------------------


def test_strip_shell_path_handles_quotes_and_escapes():
    assert strip_shell_path("'/tmp/my paper.pdf'") == "/tmp/my paper.pdf"
    assert strip_shell_path('"/tmp/my paper.pdf"') == "/tmp/my paper.pdf"
    assert strip_shell_path(r"/tmp/my\ paper\ \(1\).pdf") == "/tmp/my paper (1).pdf"


def test_parse_custom_inputs_mixed_urls_and_local_pdfs(tmp_path):
    pdf1 = _make_sample_pdf(tmp_path / "alpha paper.pdf")
    pdf2 = _make_sample_pdf(tmp_path / "beta.pdf")
    not_pdf = tmp_path / "notes.txt"
    not_pdf.write_text("just plain text", encoding="utf-8")

    raw = "\n".join([
        "# comment line ignored",
        "https://arxiv.org/abs/2609.24972",
        f"'{pdf1}'",
        f"file://{pdf2}",
        # Duplicate should be silently deduplicated
        "https://arxiv.org/abs/2609.24972",
        str(tmp_path / "missing.pdf"),
        str(not_pdf),
    ])

    parsed = parse_custom_inputs(raw)
    assert len(parsed.papers) == 3
    assert parsed.papers[0] == {"title": "", "url": "https://arxiv.org/abs/2609.24972", "force": "true"}
    assert parsed.papers[1] == {"title": "", "url": f"file://{pdf1.resolve()}", "force": "true"}
    assert parsed.papers[2] == {"title": "", "url": f"file://{pdf2.resolve()}", "force": "true"}

    assert len(parsed.errors) == 2
    assert "file not found" in parsed.errors[0].lower()
    assert "not a pdf" in parsed.errors[1].lower()


def test_openable_url_for_paper_rewrites_acm_to_pdf():
    assert openable_url_for_paper("https://dl.acm.org/doi/abs/10.1145/3600001.3600002") == (
        "https://dl.acm.org/doi/pdf/10.1145/3600001.3600002"
    )
    assert openable_url_for_paper("https://arxiv.org/abs/2501.00001") == "https://arxiv.org/abs/2501.00001"


# ---------------------------------------------------------------------------
# tui.llm_detector
# ---------------------------------------------------------------------------


def test_probe_order_puts_preferred_first():
    assert probe_order("omlx") == ["omlx", "lmstudio"]
    assert probe_order("lmstudio") == ["lmstudio", "omlx"]


def test_detect_loaded_llm_falls_back_to_other_framework(monkeypatch):
    monkeypatch.setattr(config, "LLM_FRAMEWORK", "omlx")
    monkeypatch.setattr(config, "OMLX_MODEL", "openai:stale-model")
    monkeypatch.setattr(config, "LM_STUDIO_MODEL", "openai:stale-lms")

    monkeypatch.setattr(
        FrameworkManager,
        "get_server_status",
        classmethod(lambda cls, fw=None: {"status": "ON" if fw == "lmstudio" else "OFF"}),
    )
    monkeypatch.setattr(
        FrameworkManager,
        "get_loaded_model",
        classmethod(lambda cls, fw=None: "qwen3-32b" if fw == "lmstudio" else None),
    )
    monkeypatch.setattr(
        model_settings,
        "resolve_report_settings",
        lambda key: {
            "thinking": True,
            "thinking_source": "override",
            "temperature": 0.6,
            "temperature_source": "creator",
        },
    )

    detected = detect_loaded_llm()
    assert detected.online is True
    assert detected.framework == "lmstudio"
    assert detected.model_key == "qwen3-32b"
    assert config.get_active_framework() == "lmstudio"
    assert config.get_active_model() == "openai:qwen3-32b"
    assert "LM Studio" in detected.status_text()
    assert "thinking=on (override)" in detected.status_text()


def test_detect_loaded_llm_returns_offline_when_nothing_loaded(monkeypatch):
    monkeypatch.setattr(
        FrameworkManager,
        "get_server_status",
        classmethod(lambda cls, fw=None: {"status": "OFF"}),
    )
    detected = detect_loaded_llm()
    assert detected.online is False
    assert "Offline" in detected.status_text()


def test_unload_detected_model_unloads_when_loaded_and_skips_when_idle(monkeypatch):
    unloaded_calls = []

    monkeypatch.setattr(
        "tui.llm_detector.detect_loaded_llm",
        lambda preferred_framework=None: DetectedLLM(framework="omlx", model_key="Qwen3.8-27B-MLX-8bit"),
    )
    monkeypatch.setattr(
        FrameworkManager,
        "unload_models",
        classmethod(lambda cls, fw=None: unloaded_calls.append(fw) or {"status": "success"}),
    )

    ok, msg = unload_detected_model()
    assert ok is True
    assert unloaded_calls == ["omlx"]
    assert "Unloaded Qwen3.8-27B-MLX-8bit" in msg

    # When nothing is loaded, unload is skipped silently
    unloaded_calls.clear()
    monkeypatch.setattr(
        "tui.llm_detector.detect_loaded_llm",
        lambda preferred_framework=None: DetectedLLM(),
    )
    ok2, msg2 = unload_detected_model()
    assert ok2 is True
    assert unloaded_calls == []
    assert "No model loaded" in msg2


# ---------------------------------------------------------------------------
# _ThreadLogRouter per-thread line buffering & route_thread_output helper
# ---------------------------------------------------------------------------


def test_thread_log_router_line_buffering_and_route_helper():
    tty = _FakeTTY()
    router = services._ThreadLogRouter(tty)
    q: queue.Queue = queue.Queue()

    # Unregistered thread returns False from route() and flush_thread()
    assert router.route("unregistered\n") is False
    assert router.flush_thread() is False

    def worker():
        router.register(q)
        try:
            # Simulate Python print("hello") -> two separate write calls
            assert router.route("[Slot 1: Paper] hello") is True
            assert q.empty()
            assert router.route("\n") is True
            # Partial write flushed explicitly
            assert router.route("progress...") is True
            assert router.flush_thread() is True
            # Trailing partial write flushed on unregister
            assert router.route("final-without-newline") is True
        finally:
            router.unregister()

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    items = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items == [
        "[Slot 1: Paper] hello\n",
        "progress...",
        "final-without-newline",
    ]


# ---------------------------------------------------------------------------
# Rating extraction & incomplete <ratings> repair
# ---------------------------------------------------------------------------


def test_extract_ratings_handles_partial_xml_and_score_headings():
    # Mirrors Gated DeltaNet-2 report: XML <ratings> dropped <relevance_rating>,
    # while Section 3 states "**Score: 3.0 / 5**".
    report = """# Gated DeltaNet-2

## 2. Quality Rating

**Score: 3.5 / 5** (solid engineering work)

## 3. Relevance to User Interests

**Score: 3.0 / 5**

### 6. Ratings

<ratings>
  <quality_rating>3.5</quality_rating>
  <quality_justification>Good math.</quality_justification>
  <relevance_justification>Moderate background relevance.</relevance_justification>
</ratings>
"""
    assert services.extract_ratings(report) == (3.5, 3.0)

    # Also handles bold-colon variants when XML block is absent
    report_no_xml = """## 2. Quality Rating

**Quality Score:** 4.0 / 5

## 3. Relevance to User Interests

**Relevance Score:** 2.5/5
"""
    assert services.extract_ratings(report_no_xml) == (4.0, 2.5)


def test_ensure_ratings_block_repairs_incomplete_xml_in_place(monkeypatch):
    import types
    import agent

    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            content = (
                "<ratings>\n"
                "  <quality_rating>3.5</quality_rating>\n"
                "  <quality_justification>Solid.</quality_justification>\n"
                "  <relevance_rating>3.0</relevance_rating>\n"
                "  <relevance_justification>Relevant.</relevance_justification>\n"
                "</ratings>"
            )
            msg = types.SimpleNamespace(content=content)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

    fake_client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setattr(agent, "get_client", lambda: fake_client)

    incomplete = (
        "## 2. Quality Rating\n**Score: 3.5 / 5**\n\n"
        "## 3. Relevance to User Interests\n**Score: 3.0 / 5**\n\n"
        "### 6. Ratings\n\n"
        "<ratings>\n"
        "  <quality_rating>3.5</quality_rating>\n"
        "  <quality_justification>Solid.</quality_justification>\n"
        "  <relevance_justification>Relevant.</relevance_justification>\n"
        "</ratings>"
    )
    repaired = agent.ensure_ratings_block(incomplete)
    assert len(calls) == 1
    assert repaired.count("### 6. Ratings") == 1
    assert repaired.count("<ratings>") == 1
    assert services.extract_ratings(repaired) == (3.5, 3.0)

    # Already-complete block should not trigger any follow-up LLM call
    calls.clear()
    unchanged = agent.ensure_ratings_block(repaired)
    assert calls == []
    assert unchanged == repaired
