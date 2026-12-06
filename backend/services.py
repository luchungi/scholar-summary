import os
import sys
import queue
import io
import difflib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional

import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse
from sqlmodel import Session, select
from backend.models import Run, Paper, EmailAlert
from backend.database import engine
from backend.review_scheduler import (ReviewScheduler, estimate_prompt_tokens, is_capacity_abort,
                                      review_output_reserve_tokens)
import re
import openreview_client
import web_search

def _extract_section_score(sec: str, first_line: str) -> Optional[float]:
    """Extracts a 0..5 rating/score from a Quality or Relevance markdown section."""
    patterns = (
        # Score directly in the section heading, e.g. "## 3. Relevance: 3.0 / 5"
        (first_line, r'(?:(?:quality|relevance)\s+)?(?:rating|score)?\*?\*?\s*:?\s*\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5'),
        # Explicit labeled rating/score in the section body, e.g. "**Score: 3.0 / 5**", "**Score:** 3.0 / 5"
        (sec, r'(?:quality\s+|relevance\s+)?(?:rating|score)\s*(?:\*\*:\*\*|:\*\*|\*\*:|:)\s*\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5'),
        # Uncolonized labeled rating/score, e.g. "**Relevance Score** 3.0 / 5"
        (sec, r'(?:quality\s+|relevance\s+)?(?:rating|score)\*?\*?\s+\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5'),
    )
    for text, pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                val = float(match.group(1))
                if 0.0 <= val <= 5.0:
                    return val
            except ValueError:
                pass
    return None

def extract_ratings(content: str):
    quality_rating = None
    relevance_rating = None

    # Try XML tags extraction first
    q_match = re.search(r'<quality_rating>\s*([0-9.]+)\s*</quality_rating>', content, re.DOTALL | re.IGNORECASE)
    if q_match:
        try:
            quality_rating = float(q_match.group(1))
        except ValueError:
            pass

    r_match = re.search(r'<relevance_rating>\s*([0-9.]+)\s*</relevance_rating>', content, re.DOTALL | re.IGNORECASE)
    if r_match:
        try:
            relevance_rating = float(r_match.group(1))
        except ValueError:
            pass

    if quality_rating is not None and relevance_rating is not None:
        return quality_rating, relevance_rating

    sections = re.split(r'^(?=#{1,4}\s+)', content, flags=re.MULTILINE)

    for sec in sections:
        lines = sec.splitlines()
        first_line = lines[0] if lines else ''
        if quality_rating is None and re.search(r'quality\s+(?:rating|score)', first_line, re.IGNORECASE):
            quality_rating = _extract_section_score(sec, first_line)

        elif relevance_rating is None and re.search(r'relevance\s+(?:to\s+)?user\s+interests|relevance\s+(?:rating|score)', first_line, re.IGNORECASE):
            relevance_rating = _extract_section_score(sec, first_line)

    # Global fallback if not found in sections
    if quality_rating is None:
        match = re.search(r'\*?\*?(?:rating|score)\*?\*?:?\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5', content, re.IGNORECASE)
        if match:
            val = float(match.group(1))
            if 0.0 <= val <= 5.0:
                quality_rating = val

    if relevance_rating is None:
        match = re.search(r'relevance(?:\s+(?:rating|score))?\*?\*?:?\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5', content, re.IGNORECASE)
        if match:
            val = float(match.group(1))
            if 0.0 <= val <= 5.0:
                relevance_rating = val
        else:
            all_ratings = re.findall(r'\*?\*?(?:rating|score)\*?\*?:?\*?\*?\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*5', content, re.IGNORECASE)
            if len(all_ratings) >= 2:
                val = float(all_ratings[1])
                if 0.0 <= val <= 5.0:
                    relevance_rating = val

    return quality_rating, relevance_rating

# Import original components from root folder
sys.path.append(str(Path(__file__).resolve().parents[1]))
import config
import gmail_fetcher
import paper_retriever
import agent
from main import (
    ensure_interests_file,
    sanitize_filename,
    print_diff,
    normalize_url,
    remove_duplicate_links
)

# In-memory dictionary to hold live log queues for running jobs
active_logs: Dict[int, queue.Queue] = {}

class _ThreadLogRouter(io.TextIOBase):
    """
    Routes writes to per-thread queues. Threads that haven't registered a queue
    fall through to the original stream, so concurrent runs can never
    cross-contaminate each other's log streams.

    Buffers partial writes per thread until a newline (or flush/unregister) so
    concurrent workers calling `print(...)` never interleave mid-line.

    Proxies TTY and stream metadata methods (isatty, fileno, encoding, etc.) to
    the fallback stream so terminal frameworks like Textual continue to detect
    and drive the underlying TTY cleanly after importing backend.services.
    """
    def __init__(self, fallback):
        self.fallback = fallback
        self.routes: Dict[int, queue.Queue] = {}
        self._buffers: Dict[int, str] = {}
    def register(self, q: queue.Queue):
        tid = threading.get_ident()
        self.routes[tid] = q
        self._buffers.setdefault(tid, "")
    def unregister(self):
        tid = threading.get_ident()
        q = self.routes.pop(tid, None)
        buf = self._buffers.pop(tid, "")
        if q is not None and buf:
            q.put(buf)
    def route(self, s: str) -> bool:
        """Routes `s` to the current thread's queue if registered; returns True if handled."""
        tid = threading.get_ident()
        q = self.routes.get(tid)
        if q is None:
            return False
        if not s:
            return True
        buf = self._buffers.get(tid, "") + s
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            q.put(line + "\n")
        self._buffers[tid] = buf
        return True
    def flush_thread(self) -> bool:
        """Flushes any buffered partial line for the current thread if registered."""
        tid = threading.get_ident()
        q = self.routes.get(tid)
        if q is None:
            return False
        buf = self._buffers.get(tid, "")
        if buf:
            self._buffers[tid] = ""
            q.put(buf)
        return True
    def write(self, s):
        if self.route(s):
            return len(s)
        return self.fallback.write(s)
    def flush(self):
        if not self.flush_thread():
            self.fallback.flush()
    def isatty(self):
        return self.fallback.isatty()
    def fileno(self):
        return self.fallback.fileno()
    @property
    def encoding(self):
        return getattr(self.fallback, "encoding", "utf-8")
    @property
    def errors(self):
        return getattr(self.fallback, "errors", "replace")
    def __getattr__(self, name):
        return getattr(self.fallback, name)

# Install the routers once at import time
_stdout_router = _ThreadLogRouter(sys.stdout)
_stderr_router = _ThreadLogRouter(sys.stderr)
sys.stdout = _stdout_router
sys.stderr = _stderr_router

def route_thread_output(text: str, stderr: bool = False) -> bool:
    """
    Routes `text` to the current thread's registered LogCapture queue, if any.
    Returns True if the current thread is captured (and `text` was queued).

    Used by hosts that temporarily redirect `sys.stdout` / `sys.stderr` (such
    as Textual's `_PrintCapture` inside `App.run()`), which otherwise bypass
    the module-level `_stdout_router` / `_stderr_router`.
    """
    router = _stderr_router if stderr else _stdout_router
    return router.route(text)

def flush_thread_output(stderr: bool = False) -> bool:
    """Flushes any buffered partial line for a LogCapture-registered thread."""
    router = _stderr_router if stderr else _stdout_router
    return router.flush_thread()

class LogCapture:
    """
    Context manager routing the current thread's stdout/stderr to a queue.
    """
    def __init__(self, q: queue.Queue):
        self.q = q
    def __enter__(self):
        _stdout_router.register(self.q)
        _stderr_router.register(self.q)
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        _stdout_router.unregister()
        _stderr_router.unregister()

# Single-active-run guard: LM Studio serves one model, so overlapping runs only
# contend for it. POST /api/runs returns the active run instead of starting another.
_run_state_lock = threading.Lock()
_active_run_id: Optional[int] = None
_db_write_lock = threading.Lock()

def get_active_run() -> Optional[Run]:
    with _run_state_lock:
        rid = _active_run_id
    if rid is None:
        return None
    with Session(engine) as session:
        run = session.get(Run, rid)
    if run and run.status == "running":
        return run
    return None

def mark_active_run_interrupted() -> Optional[int]:
    """
    Marks the in-flight run as failed so no row is left at "running" once the backend
    process is killed (decision 0011). Returns the run id that was marked, else None.
    """
    run = get_active_run()
    if not run:
        return None
    run_id = run.id
    with Session(engine) as session:
        db_run = session.get(Run, run_id)
        if db_run and db_run.status == "running":
            db_run.status = "failed"
            session.add(db_run)
            session.commit()
    _clear_active_run(run_id)
    return run_id

def reconcile_stale_runs() -> int:
    """
    Marks any Run rows still stuck at status="running" from a prior crash or
    hard Ctrl-C as "failed" (T-017). Skips any run actively tracked in memory
    by this process. Returns the number of rows reconciled.
    """
    with _run_state_lock:
        active_id = _active_run_id

    reconciled = 0
    with _db_write_lock:
        with Session(engine) as session:
            stale_runs = session.exec(select(Run).where(Run.status == "running")).all()
            for db_run in stale_runs:
                if active_id is not None and db_run.id == active_id:
                    continue
                db_run.status = "failed"
                session.add(db_run)
                reconciled += 1
            if reconciled:
                session.commit()
    return reconciled

def _set_active_run(run_id: int):
    global _active_run_id
    with _run_state_lock:
        _active_run_id = run_id

def _clear_active_run(run_id: int):
    global _active_run_id
    with _run_state_lock:
        if _active_run_id == run_id:
            _active_run_id = None

def _extract_canonical_id(url: str) -> Optional[str]:
    """
    Extracts a canonical paper identifier from a URL so the same paper is
    recognized across different links (abs vs pdf, v1 vs v2, doi resolver, etc.).
    """
    m = re.search(r'arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(?:v\d+)?', url, re.IGNORECASE)
    if m:
        return f"arxiv:{m.group(1)}"
    m = re.search(r'doi\.org/(10\.\d{4,9}/[^\s?#]+)', url, re.IGNORECASE)
    if m:
        return f"doi:{m.group(1).lower()}"
    m = re.search(r'ssrn\.com/.*abstract(?:_id)?=(\d+)', url, re.IGNORECASE)
    if m:
        return f"ssrn:{m.group(1)}"
    return None

def _normalize_title(title: str) -> str:
    """
    Lowercases and strips everything but alphanumerics, so spacing glitches and
    glued words from Scholar alerts ('forportfolioestimation') compare equal.
    """
    return re.sub(r'[^a-z0-9]', '', (title or "").lower())

TITLE_MATCH_RATIO = 0.90
MIN_TITLE_MATCH_LEN = 20  # don't fuzzy-match very short/generic titles

def annotate_links_with_history(alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Marks alert links that correspond to papers already in the DB.
    Layered matching: exact normalized URL -> canonical ID (arXiv/DOI/SSRN) ->
    fuzzy normalized-title similarity. Adds previous_status, match_type, and
    matched_title to each matched link.
    """
    with Session(engine) as session:
        papers = session.exec(select(Paper)).all()

    # Prefer successful papers when several records exist for the same key
    papers.sort(key=lambda p: 0 if p.status == "success" else 1)

    by_url: Dict[str, Paper] = {}
    by_id: Dict[str, Paper] = {}
    title_index: List[tuple] = []
    for p in papers:
        if p.url and p.url not in by_url:
            by_url[p.url] = p
        cid = _extract_canonical_id(p.url or "")
        if cid and cid not in by_id:
            by_id[cid] = p
        norm = _normalize_title(p.title)
        if len(norm) >= MIN_TITLE_MATCH_LEN:
            title_index.append((norm, p))

    for alert in alerts:
        for link in alert.get("links", []):
            url = (link.get("url") or "").strip()
            title = link.get("title") or ""

            match, match_type = by_url.get(url), "url"
            if not match:
                cid = _extract_canonical_id(url)
                match, match_type = (by_id.get(cid), "id") if cid else (None, None)
            if not match:
                norm = _normalize_title(title)
                if len(norm) >= MIN_TITLE_MATCH_LEN:
                    best, best_ratio = None, 0.0
                    for norm_title, p in title_index:
                        ratio = difflib.SequenceMatcher(None, norm, norm_title).ratio()
                        if ratio > best_ratio:
                            best_ratio, best = ratio, p
                    if best_ratio >= TITLE_MATCH_RATIO:
                        match, match_type = best, "title"

            if match:
                link["previous_status"] = match.status
                link["match_type"] = match_type
                link["matched_title"] = match.title

    return alerts

def get_latest_alerts_from_gmail() -> List[Dict[str, Any]]:
    """
    Fetches Gmail Google Alerts, syncs new ones to the DB, and returns alert structures.
    """
    config.validate_config()
    raw_alerts = gmail_fetcher.fetch_latest_alerts(
        credentials_path=config.GMAIL_CREDENTIALS_PATH,
        token_path=config.GMAIL_TOKEN_PATH,
        limit=config.MAX_EMAIL_FETCH
    )

    # Normalize URLs and deduplicate links across emails
    raw_alerts = remove_duplicate_links(raw_alerts)

    # Mark links that match papers already analyzed/failed/skipped in the DB
    raw_alerts = annotate_links_with_history(raw_alerts)

    new_alerts = []
    with Session(engine) as session:
        for alert in raw_alerts:
            # Check if this email alert was already fetched
            stmt = select(EmailAlert).where(EmailAlert.message_id == alert["id"])
            existing = session.exec(stmt).first()
            if not existing:
                db_alert = EmailAlert(
                    message_id=alert["id"],
                    subject=alert["subject"],
                    date=alert["date"],
                    processed=False
                )
                session.add(db_alert)
                new_alerts.append(alert)
        session.commit()

    return raw_alerts

def extract_web_page_title(url: str) -> Optional[str]:
    """
    Attempts to fetch the target URL and parse its HTML <title> tag.
    Special parsing is added for arXiv PDFs to extract the title from the abstract page.
    """
    try:
        resolved = paper_retriever.resolve_url(url)
        parsed = urlparse(resolved)

        # Special case for arXiv PDF: convert /pdf/... to /abs/... to parse the title
        if "arxiv.org" in parsed.netloc and "/pdf/" in parsed.path:
            abs_path = parsed.path.replace("/pdf/", "/abs/")
            # Strip trailing .pdf if present
            if abs_path.endswith(".pdf"):
                abs_path = abs_path[:-4]
            abs_url = f"https://arxiv.org{abs_path}"

            res = requests.get(abs_url, headers=paper_retriever.HEADERS, timeout=10)
            if res.status_code == 200:
                soup = BeautifulSoup(res.text, "html.parser")
                title_el = soup.find("h1", class_="title")
                if title_el:
                    # Remove "Title:" prefix
                    return title_el.text.replace("Title:", "").strip()

        # General case
        res = requests.get(resolved, headers=paper_retriever.HEADERS, timeout=10)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            if soup.title and soup.title.string:
                return soup.title.string.strip()
    except Exception as e:
        print(f"[-] Error auto-extracting web page title: {e}")
    return None

UPLOAD_HINT = "Upload the PDF to review it."

def decide_unreviewable(retrieval: Optional[Dict[str, Any]], title: str, interests: str, force: bool = False):
    """
    What to do with a paper whose full text could not be retrieved (blocked by the site,
    paywalled with only an abstract reachable, or nothing at all). It is never reviewed:
    ratings from an abstract mean nothing. If an abstract is at hand the relevance gate
    reads it, so the Failed & Skipped tab says whether the PDF is worth fetching by hand.
    Returns (status, reason, gate_score): status is "failed", or "skipped" when the gate
    scores the abstract below the threshold (never when force is set).
    """
    if not retrieval:
        return "failed", "Could not retrieve the paper text.", None
    coverage = retrieval.get("coverage")
    if coverage == "abstract":
        base = "Only the abstract is reachable (paywalled, or no PDF link found)"
    else:
        base = (retrieval.get("reason") or "Could not retrieve the paper text").rstrip(".")

    gate_text = retrieval.get("abstract") or (retrieval.get("text") if coverage == "abstract" else None)
    if gate_text and config.RELEVANCE_GATE_ENABLED:
        gate_score, gate_reason = agent.assess_relevance(title, gate_text[:3000], interests)
        if gate_score is not None:
            if gate_score < config.RELEVANCE_GATE_THRESHOLD and not force:
                return "skipped", f"Abstract only. {gate_reason}".strip(), gate_score
            return "failed", f"{base}; abstract relevance {gate_score:g}/5. {UPLOAD_HINT}", gate_score
    return "failed", f"{base}. {UPLOAD_HINT}", None

def scan_for_downloaded_pdfs() -> Dict[str, Any]:
    """
    Looks in config.PDF_WATCH_DIR for PDFs of failed or skipped papers (decision 0020).
    A PDF matches a paper when its first pages print the DOI in the paper's URL. Each match
    is recorded in the user PDF index (the file is not copied or moved); the caller starts
    the reviews. Papers whose URL has no DOI cannot match.
    """
    import academic_api
    import paper_store

    with Session(engine) as session:
        stmt = (select(Paper).where(Paper.status.in_(["failed", "skipped"]))
                .order_by(Paper.date_processed.desc()))
        papers = session.exec(stmt).all()

    by_doi: Dict[str, Paper] = {}
    for paper in papers:
        doi = academic_api.extract_doi_from_url(paper.url or "")
        if doi and doi.lower() not in by_doi:
            by_doi[doi.lower()] = paper

    pdfs = paper_store.recent_pdfs(config.PDF_WATCH_DIR, config.PDF_SCAN_DAYS)
    print(f"[*] PDF scan: {len(pdfs)} PDF(s) from the last {config.PDF_SCAN_DAYS:g} days in "
          f"{config.PDF_WATCH_DIR}, {len(by_doi)} failed or skipped paper(s) with a DOI.")
    matches = []
    for doi, path in paper_store.match_pdfs(pdfs, by_doi.keys()).items():
        paper = by_doi[doi]
        paper_store.register(paper.url, str(path), paper.title)
        print(f"[+] {path.name} is paper #{paper.id}: {paper.title}")
        matches.append({"id": paper.id, "title": paper.title, "url": paper.url, "file": path.name})

    active = get_active_run()
    return {
        "folder": config.PDF_WATCH_DIR,
        "pdfs_checked": len(pdfs),
        "papers_with_doi": len(by_doi),
        "matches": matches,
        "active_run": active.id if active else None,
    }

def _record_failed_paper(run_id: int, url: str, title: str, reason: Optional[str] = None):
    # reason goes in skip_reason, which the Failed & Skipped tab shows under the title.
    with _db_write_lock:
        with Session(engine) as session:
            stmt = select(Paper).where(Paper.url == url, Paper.status == "failed")
            existing_failed = session.exec(stmt).first()
            if not existing_failed:
                db_paper = Paper(
                    title=title,
                    url=url,
                    status="failed",
                    run_id=run_id,
                    skip_reason=reason
                )
                session.add(db_paper)
            else:
                existing_failed.title = title
                existing_failed.date_processed = datetime.now(timezone.utc).replace(tzinfo=None)
                existing_failed.run_id = run_id
                existing_failed.skip_reason = reason
                session.add(existing_failed)
            session.commit()

def _record_skipped_paper(run_id: int, url: str, title: str, gate_score: Optional[float], gate_reason: str):
    with _db_write_lock:
        with Session(engine) as session:
            stmt = select(Paper).where(Paper.url == url, Paper.status == "skipped")
            existing_skipped = session.exec(stmt).first()
            if not existing_skipped:
                existing_skipped = Paper(title=title, url=url, status="skipped", run_id=run_id)
            existing_skipped.title = title
            existing_skipped.relevance_rating = gate_score
            existing_skipped.skip_reason = gate_reason
            existing_skipped.date_processed = datetime.now(timezone.utc).replace(tzinfo=None)
            existing_skipped.run_id = run_id
            session.add(existing_skipped)
            session.commit()

def _record_success_paper(run_id: int, url: str, title: str, report_path: str, q_val: Optional[float], r_val: Optional[float]):
    with _db_write_lock:
        with Session(engine) as session:
            db_paper = Paper(
                title=title,
                url=url,
                status="success",
                report_path=report_path,
                run_id=run_id,
                quality_rating=q_val,
                relevance_rating=r_val
            )
            session.add(db_paper)
            # Delete any previous failed/skipped records for this URL
            stmt = select(Paper).where(
                Paper.url == url,
                Paper.status.in_(["failed", "skipped"])
            )
            for existing in session.exec(stmt).all():
                session.delete(existing)
            session.commit()

def review_cooldown_seconds() -> float:
    """
    Cool-down after long reviews (decisions 0014, 0021). The configured value applies with
    oMLX's prompt cache off, or on with oMLX >= 0.7.3, which honours the app's
    X-oMLX-Cache-Store: off header. Older or unreachable oMLX with the cache on saves every
    prompt to SSD with a 12-20 GB spike for 45-60s, so use the longer value and warn.
    """
    seconds = config.REVIEW_COOLDOWN_SECONDS
    if config.get_active_framework() == "omlx" and config.get_omlx_cache_enabled():
        from backend.framework_manager import OMLXBackend
        version = OMLXBackend.get_version()
        if config.version_at_least(version, config.OMLX_CACHE_STORE_HEADER_MIN_VERSION):
            # The app's requests carry X-oMLX-Cache-Store: off, so nothing is saved (0021).
            print(f"[+] oMLX {version}: prompt cache on, but the app's requests skip saving to it.")
            return seconds
        print(f"[!] oMLX's prompt cache is on (~/.omlx/settings.json cache.enabled). It saves every "
              f"review's prompt to SSD with a 12-20 GB memory spike and is never reused here; "
              f"oMLX {version or '(version unknown)'} ignores the app's request to skip it. Update oMLX to "
              f"0.7.3 or later, or turn the cache off for batch runs. Using a {max(seconds, config.REVIEW_COOLDOWN_SECONDS_CACHE_ON):.0f}s "
              f"cool-down after long reviews meanwhile.")
        seconds = max(seconds, config.REVIEW_COOLDOWN_SECONDS_CACHE_ON)
    return seconds

def _print_research(research: "web_search.Research", tag: str = "") -> None:
    """Every query goes in the run log; the full record is in the web search log."""
    prefix = f"{tag} " if tag else ""
    print(f"{prefix}{web_search.describe(research)}")
    for query in research.queries:
        note = f" ({query['error']})" if query.get("error") else ""
        print(f"{prefix}  [{query['purpose']}] {query['query']} -> {query['status']}{note}")

def run_paper_processing_task(
    run_id: int,
    papers_to_process: List[Dict[str, str]],
    q: queue.Queue
):
    """
    Batch task runner (docs/agent/decisions/0012):
    - Triage: papers are fetched, titled and relevance-gated config.TRIAGE_CONCURRENCY
      at a time; each paper that passes goes to the review scheduler as soon as it is ready.
    - Review: ReviewScheduler admits reviews by token budget, longest first, with a
      staggered prefill and one retry after a server memory abort.
    """
    with LogCapture(q):
        print(f"[+] Starting paper processing run {run_id} at {datetime.now()}")
        print(f"[+] Papers in batch: {len(papers_to_process)}")
        openreview_client.reset_login_failure()

        counts = {"success": 0, "failure": 0, "skipped": 0, "queued": 0}
        counts_lock = threading.Lock()

        def bump(key: str):
            with counts_lock:
                counts[key] += 1

        # Load user interests
        try:
            current_interests = ensure_interests_file()
        except Exception as e:
            print(f"[-] Error loading user interests: {e}")
            current_interests = ""

        max_concurrency = config.get_max_concurrent_reviews()
        # Output tokens the budget counts per review: larger with thinking on (decision 0021).
        output_reserve = review_output_reserve_tokens()
        print(f"[+] Review scheduling: up to {max_concurrency} review(s) at once within a "
              f"{config.REVIEW_TOKEN_BUDGET}-token budget, counting {output_reserve} output tokens per review "
              f"(detected RAM: {config.get_system_ram_gb():.1f} GB); "
              f"triage runs {config.TRIAGE_CONCURRENCY} paper(s) at a time.")

        # =========================================================================
        # REVIEW: token-budget scheduler fed by triage
        # =========================================================================
        def prepare_fn(paper: Dict[str, Any], tag: str, release_prefill):
            # Kept on the paper so a capacity retry of the review does not search again.
            if paper.get("research") is not None:
                release_prefill()
                return
            research = web_search.research_paper(
                paper["title"], paper["paper_text"], agent.decide_web_searches,
                after_decide=release_prefill, should_reraise=is_capacity_abort,
            )
            paper["research"] = research
            _print_research(research, tag)

        def review_fn(paper: Dict[str, Any], tag: str, on_first_token):
            print(f"{tag} Starting report generation using model: {config.get_active_model()}...")
            return agent.generate_paper_report(
                paper["title"], paper["url"], paper["paper_text"], current_interests,
                paper["access_info"], on_first_token=on_first_token,
                web_research=paper.get("research"),
            )

        def on_review_done(paper: Dict[str, Any], tag: str, report: Optional[str], error: Optional[BaseException]):
            p_title, p_url, p_access = paper["title"], paper["url"], paper["access_info"]
            if error is not None:
                print(f"{tag} [-] Error generating report: {error}")
                web_search.log_review(paper.get("research"), run_id=run_id, paper_title=p_title, paper_url=p_url,
                                      report=None, report_path=None, outcome="failed")
                bump("failure")
                if is_capacity_abort(error):
                    reason = f"LLM server aborted the review for capacity, also on retry: {error}"
                else:
                    reason = f"Report generation failed: {error}"
                _record_failed_paper(run_id, p_url, p_title, reason=reason[:500])
                return
            try:
                header = f"# {p_title}\n\n**Link**: [{p_url}]({p_url})\n\n"
                if p_access:
                    header += f"**Source**: {p_access}\n\n"
                full_report = header + "---\n\n" + report

                os.makedirs(config.REPORTS_DIR, exist_ok=True)
                safe_title = sanitize_filename(p_title)
                report_path = Path(config.REPORTS_DIR) / f"report_{safe_title}.md"
                report_path.write_text(full_report, encoding="utf-8")
                print(f"{tag} [+] Report saved to {report_path}")

                q_val, r_val = extract_ratings(full_report)
                _record_success_paper(run_id, p_url, p_title, str(report_path), q_val, r_val)
                web_search.log_review(paper.get("research"), run_id=run_id, paper_title=p_title, paper_url=p_url,
                                      report=full_report, report_path=str(report_path), outcome="success")
                bump("success")
            except Exception as save_err:
                print(f"{tag} [-] Error saving report/database: {save_err}")
                web_search.log_review(paper.get("research"), run_id=run_id, paper_title=p_title, paper_url=p_url,
                                      report=None, report_path=None, outcome="failed")
                bump("failure")
                _record_failed_paper(run_id, p_url, p_title, reason=f"Saving the report failed: {save_err}"[:500])

        scheduler = ReviewScheduler(
            review_fn, on_review_done,
            max_concurrency=max_concurrency,
            token_budget=config.REVIEW_TOKEN_BUDGET,
            thread_context=lambda: LogCapture(q),
            cooldown_seconds=review_cooldown_seconds(),
            prepare_fn=prepare_fn,
        )

        # =========================================================================
        # TRIAGE: parallel fetch, title extraction and relevance gate
        # =========================================================================
        total = len(papers_to_process)

        def triage_one(idx: int, paper_info: Dict[str, str]):
            title = paper_info.get("title", "").strip()
            url = paper_info.get("url")
            force = str(paper_info.get("force", "")).lower() in ("true", "1", "yes")

            short_label = title[:35] + "..." if len(title) > 35 else (title or url or "Paper")
            print(f"\n[Triage {idx}/{total}: {short_label}] Fetching paper text from: {url}")

            # Fetch text
            paper_text = None
            retrieval = None
            try:
                retrieval = paper_retriever.retrieve_paper(url, title=title)
                if retrieval["coverage"] == "full":
                    paper_text = retrieval["text"]
            except Exception as e:
                print(f"[Triage: {short_label}] [-] Error retrieving paper: {e}")

            if not paper_text:
                # Blocked, abstract only, or nothing: recorded, never reviewed.
                db_title = title
                if not db_title or db_title in ("Manual URL Analysis", "Manual Input Paper", "Untitled"):
                    if url and url.startswith("file://"):
                        db_title = Path(url[7:]).stem.replace("_", " ").replace("-", " ").title()
                    else:
                        db_title = ((retrieval or {}).get("title") or extract_web_page_title(url)
                                    or "Manual Input Paper")
                status, reason, gate_score = decide_unreviewable(retrieval, db_title, current_interests, force)
                if status == "skipped":
                    print(f"[Triage: {short_label}] [*] Skipped on its abstract ({gate_score}/5): {reason}")
                    bump("skipped")
                    _record_skipped_paper(run_id, url, db_title, gate_score, reason)
                else:
                    print(f"[Triage: {short_label}] [-] No full text. Marked as failed: {reason}")
                    bump("failure")
                    _record_failed_paper(run_id, url, db_title, reason=reason[:500])
                return

            # Auto-extract title if generic
            if not title or title in ("Manual URL Analysis", "Manual Input Paper", "Untitled"):
                print(f"[Triage: {short_label}] [*] Extracting clean title from text using LLM...")
                extracted_title = agent.extract_paper_title(paper_text)
                if extracted_title:
                    title = extracted_title
                    print(f"[Triage: {short_label}] [+] Extracted clean title: {title}")
                else:
                    print(f"[Triage: {short_label}] [*] Fallback: extracting title from metadata...")
                    if url and url.startswith("file://"):
                        title = Path(url[7:]).stem.replace("_", " ").replace("-", " ").title()
                    else:
                        extracted_title = extract_web_page_title(url)
                        title = extracted_title if extracted_title else "Manual Input Paper"

            short_label = title[:35] + "..." if len(title) > 35 else title
            print(f"[Triage: {short_label}] [+] Retrieved {len(paper_text)} characters.")

            # Relevance pre-filter gate
            if config.RELEVANCE_GATE_ENABLED and not force:
                gate_score, gate_reason = agent.assess_relevance(title, paper_text[:3000], current_interests)
                if gate_score is not None and gate_score < config.RELEVANCE_GATE_THRESHOLD:
                    print(f"[Triage: {short_label}] [*] Skipped: relevance score {gate_score}/5 "
                          f"< threshold {config.RELEVANCE_GATE_THRESHOLD}. Reason: {gate_reason}")
                    bump("skipped")
                    _record_skipped_paper(run_id, url, title, gate_score, gate_reason)
                    return
                elif gate_score is not None:
                    print(f"[Triage: {short_label}] [+] Passed relevance gate ({gate_score}/5).")

            # Factual access note computed by retriever
            if retrieval:
                if retrieval.get("user_pdf"):
                    source_label = f"a PDF the user downloaded ({retrieval['user_pdf']})"
                elif retrieval["source"] == "pdf":
                    source_label = "PDF (downloaded and parsed)"
                else:
                    source_label = "HTML scrape of the landing page (full PDF may not have been accessible)"
                if retrieval.get("note"):
                    source_label += f" - {retrieval['note']}"
                access_info = f"Text obtained via {source_label}; {retrieval['raw_chars']} characters extracted"
                access_info += "; middle of the paper truncated to fit the context budget." if retrieval["truncated"] else "."
            else:
                access_info = None

            prompt_tokens = estimate_prompt_tokens(paper_text, current_interests) + web_search.token_reserve()
            tokens = prompt_tokens + output_reserve
            scheduler.submit(
                {"title": title, "url": url, "paper_text": paper_text, "access_info": access_info},
                tokens,
                label=title[:30] + "..." if len(title) > 30 else title,
                prompt_tokens=prompt_tokens,
            )
            bump("queued")
            print(f"[Triage: {short_label}] [+] Queued for full review (~{tokens} tokens).")

        def triage_task(idx: int, paper_info: Dict[str, str]):
            with LogCapture(q):
                try:
                    triage_one(idx, paper_info)
                except Exception as e:
                    url = paper_info.get("url")
                    title = paper_info.get("title", "").strip() or url or "Manual Input Paper"
                    print(f"[Triage {idx}/{total}] [-] Unexpected triage error: {e}")
                    bump("failure")
                    _record_failed_paper(run_id, url, title, reason=f"Triage failed: {e}"[:500])

        def run_triage():
            with LogCapture(q):
                try:
                    with ThreadPoolExecutor(max_workers=max(1, config.TRIAGE_CONCURRENCY),
                                            thread_name_prefix=f"Triage-{run_id}") as pool:
                        for idx, paper_info in enumerate(papers_to_process, 1):
                            pool.submit(triage_task, idx, paper_info)
                finally:
                    scheduler.close()
                print(f"\n[*] Triage finished: {counts['queued']} of {total} paper(s) queued for full review.")

        triage_thread = threading.Thread(target=run_triage, name=f"TriageCoordinator-{run_id}")
        triage_thread.start()
        scheduler.run()
        triage_thread.join()

        # Complete run updates
        success_count, failure_count, skipped_count = counts["success"], counts["failure"], counts["skipped"]
        print(f"\n[+] Run {run_id} finished! Succeeded: {success_count}, "
              f"Failed: {failure_count}, Skipped (low relevance): {skipped_count}")
        with _db_write_lock:
            with Session(engine) as session:
                db_run = session.get(Run, run_id)
                if db_run:
                    db_run.status = "completed" if failure_count == 0 else "failed"
                    db_run.papers_processed = success_count
                    db_run.papers_failed = failure_count
                    session.add(db_run)
                    session.commit()

    _clear_active_run(run_id)
    # Signal the end of logging
    q.put(None)

def start_paper_run(papers_to_process: List[Dict[str, str]], emails_fetched: int = 0) -> Run:
    """
    Creates a Run entry in the DB, launches the thread runner, and initializes the log queue.
    If a run is already in progress, returns that run instead of starting another.
    """
    existing = get_active_run()
    if existing:
        print(f"[*] Run {existing.id} is already in progress; not starting a new run.")
        return existing

    with Session(engine) as session:
        db_run = Run(
            status="running",
            emails_fetched=emails_fetched
        )
        session.add(db_run)
        session.commit()
        session.refresh(db_run)

        run_id = db_run.id

    q = queue.Queue()
    active_logs[run_id] = q
    _set_active_run(run_id)

    # Daemon thread ensures exiting the TUI after confirming mid-run interruption
    # does not hang waiting for an in-flight LLM HTTP call to time out.
    t = threading.Thread(
        target=run_paper_processing_task,
        args=(run_id, papers_to_process, q),
        daemon=True,
    )
    t.start()

    return db_run

def run_uploaded_paper_task(
    run_id: int,
    file_path: str,
    original_filename: str,
    q: queue.Queue
):
    """
    Synchronous task runner that processes an uploaded PDF in a background thread,
    capturing stdout to the SSE queue.
    """
    with LogCapture(q):
        print(f"[+] Starting manual PDF upload processing run {run_id} at {datetime.now()}")
        print(f"[+] File: {original_filename}")
        
        # 1. Read file bytes
        try:
            with open(file_path, "rb") as f:
                pdf_bytes = f.read()
        except Exception as e:
            print(f"[-] Failed to read uploaded file: {e}")
            with Session(engine) as session:
                db_run = session.get(Run, run_id)
                if db_run:
                    db_run.status = "failed"
                    db_run.papers_failed = 1
                    session.add(db_run)
                    session.commit()
            if os.path.exists(file_path):
                os.remove(file_path)
            _clear_active_run(run_id)
            q.put(None)
            return

        # 2. Extract text
        print("[+] Extracting text from PDF...")
        text = paper_retriever.extract_text_from_pdf(pdf_bytes)
        if not text.strip():
            print("[-] Failed to extract any text from the PDF.")
            with Session(engine) as session:
                db_run = session.get(Run, run_id)
                if db_run:
                    db_run.status = "failed"
                    db_run.papers_failed = 1
                    session.add(db_run)
                    session.commit()
            if os.path.exists(file_path):
                os.remove(file_path)
            _clear_active_run(run_id)
            q.put(None)
            return

        raw_chars = len(text)
        text, was_truncated = paper_retriever.prepare_paper_text(text)
        access_info = f"Text extracted from a user-uploaded PDF; {raw_chars} characters extracted"
        access_info += "; middle of the paper truncated to fit the context budget." if was_truncated else "."

        # 3. Extract title
        print("[+] Extracting paper title using LLM...")
        title = agent.extract_paper_title(text)
        if not title:
            title = Path(original_filename).stem.replace("_", " ").replace("-", " ").title()
        print(f"[+] Paper Title: {title}")

        # 4. Generate report
        research = None
        try:
            current_interests = ensure_interests_file()
            research = web_search.research_paper(title, text, agent.decide_web_searches)
            _print_research(research)
            print(f"[+] Generating summary report using model: {config.get_active_model()}...")
            report = agent.generate_paper_report(title, "Uploaded File", text, current_interests, access_info,
                                                 web_research=research)
            report = f"# {title}\n\n**Source**: Uploaded PDF ({original_filename})\n\n**Extraction**: {access_info}\n\n---\n\n" + report

            # Save report file
            os.makedirs(config.REPORTS_DIR, exist_ok=True)
            safe_title = sanitize_filename(title)
            report_path = Path(config.REPORTS_DIR) / f"report_{safe_title}.md"
            report_path.write_text(report, encoding="utf-8")
            print(f"[+] Report saved to {report_path}")
            web_search.log_review(research, run_id=run_id, paper_title=title, paper_url=f"file://{original_filename}",
                                  report=report, report_path=str(report_path), outcome="success")

            # Extract ratings
            q_val, r_val = extract_ratings(report)

            # Save Paper to database
            with Session(engine) as session:
                db_paper = Paper(
                    title=title,
                    url=f"file://{original_filename}",
                    status="success",
                    report_path=str(report_path),
                    run_id=run_id,
                    quality_rating=q_val,
                    relevance_rating=r_val
                )
                session.add(db_paper)
                session.commit()

            # Update DB run to completed
            with Session(engine) as session:
                db_run = session.get(Run, run_id)
                if db_run:
                    db_run.status = "completed"
                    db_run.papers_processed = 1
                    session.add(db_run)
                    session.commit()

        except Exception as e:
            print(f"[-] Error generating report: {e}")
            web_search.log_review(research, run_id=run_id, paper_title=title, paper_url=f"file://{original_filename}",
                                  report=None, report_path=None, outcome="failed")
            with Session(engine) as session:
                db_paper = Paper(
                    title=title,
                    url=f"file://{original_filename}",
                    status="failed",
                    run_id=run_id
                )
                session.add(db_paper)
                
                db_run = session.get(Run, run_id)
                if db_run:
                    db_run.status = "failed"
                    db_run.papers_failed = 1
                    session.add(db_run)
                session.commit()

        finally:
            # Clean up temp file
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                    print("[+] Cleaned up temporary upload file.")
                except Exception as clean_err:
                    print(f"[-] Error removing temp file: {clean_err}")

    _clear_active_run(run_id)
    # Signal end of queue
    q.put(None)

def start_uploaded_paper_run(file_path: str, original_filename: str) -> Run:
    """
    Creates a Run entry in the DB, launches the thread runner for the uploaded file,
    and initializes the log queue.
    """
    existing = get_active_run()
    if existing:
        # Unlike Gmail runs, silently attaching to another run would drop the uploaded file
        if os.path.exists(file_path):
            os.remove(file_path)
        raise RuntimeError(
            f"Run {existing.id} is already in progress. Wait for it to finish before uploading."
        )

    with Session(engine) as session:
        db_run = Run(
            status="running",
            emails_fetched=0
        )
        session.add(db_run)
        session.commit()
        session.refresh(db_run)
        run_id = db_run.id

    q = queue.Queue()
    active_logs[run_id] = q
    _set_active_run(run_id)

    t = threading.Thread(
        target=run_uploaded_paper_task,
        args=(run_id, file_path, original_filename, q)
    )
    t.start()

    return db_run

