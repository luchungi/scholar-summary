# 0026: Lightweight Textual TUI review runner, live log bridge, and incomplete-ratings hardening

- Status: Accepted
- Date: 2026-12-06
- Context: Keeping a browser and the React/Vite + FastAPI web app open while running batch reviews
  adds avoidable memory overhead on unified-memory Macs. A lightweight terminal review runner
  (`uv run scholar-tui`) lets the user run Google Scholar alert syncs, custom URL/local-PDF reviews,
  and failed/skipped retries without starting FastAPI/uvicorn or a browser, then unloads the
  resident LLM on exit so the web UI can be opened cleanly to read reports with KaTeX.
  Live testing on 2026-12-06 surfaced two issues:
  1. Textual wraps `App._process_messages()` in `redirect_stdout(self._capture_stdout)` /
     `redirect_stderr(self._capture_stderr)`, replacing `sys.stdout`/`sys.stderr` and bypassing
     `backend.services._stdout_router`. Background `LogCapture(q)` threads wrote into Textual's
     `_PrintCapture` instead of `active_logs[run_id]`, leaving Tab 4 (Run Logs) empty during runs.
  2. The *Gated DeltaNet-2* report (#504) emitted `<quality_rating>3.5</quality_rating>` and
     `<relevance_justification>` inside `<ratings>` but omitted `<relevance_rating>`, while writing
     `**Score: 3.0 / 5**` under `## 3. Relevance to User Interests`. `ensure_ratings_block()` only
     checked for `<ratings>...</ratings>` and skipped repair, and `extract_ratings()` only matched
     `Rating:`, leaving `relevance_rating = NULL` in SQLite.
- Decision:
  1. Textual TUI (`tui/` package, `scholar-tui` CLI script in `pyproject.toml`): four tabs (Sync
     Alerts, Custom Review, Failed & Skipped, Run Logs) talking directly to `backend.services` and
     SQLite without importing FastAPI or uvicorn.
  2. External LLM detection & exit-time unload (`tui/llm_detector.py`): probes oMLX and LM Studio
     (preferred framework first, then fallback) without starting/stopping servers or mutating
     `.env`, resolves report settings in memory, and automatically unloads any resident model on
     exit (confirming and calling `mark_active_run_interrupted()` if quitting mid-run; calling
     `reconcile_stale_runs()` on startup for T-017).
  3. Sync Alerts default selection (`tui/app.py` and `frontend/src/components/SyncPreview.tsx`): all
     fetched alerts start unticked; re-ticking a previously skipped paper sets `force="true"` to
     bypass the relevance gate.
  4. Non-destructive `file://` PDF retrieval (`paper_retriever.py`, `tui/inputs.py`): local PDFs
     submitted via Custom Review are read in place without copying or deleting so EndNote export
     can attach them later.
  5. Live log routing across Textual (`backend/services.py`, `tui/app.py`): `_ThreadLogRouter`
     proxies TTY methods, buffers partial writes per thread until newline/flush/unregister (so
     concurrent `[Triage]` and `[Slot N]` prints never interleave mid-line), and exposes
     `route_thread_output()` / `flush_thread_output()`. `ScholarTUI._print()` and `_flush()` forward
     output from `LogCapture`-registered threads straight to their run log queue while letting
     unregistered output fall through to Textual.
  6. Incomplete `<ratings>` repair & `Score:` extraction (`agent.py`, `backend/services.py`):
     `ensure_ratings_block()` now requires both numeric `<quality_rating>` and `<relevance_rating>`
     inside `<ratings>` and replaces an incomplete block in-place when repaired; `extract_ratings()`
     also recognizes `Score:` / `Quality Score:` / `Relevance Score:` (bounded to `0..5`) in
     Sections 2–3. Backfilled paper #504 (*Gated DeltaNet-2*) in `scholar_summary.db` to `(3.5, 3.0)`.
- Alternatives considered:
  - Reassigning `sys.stdout = _stdout_router` inside `LogCapture.__enter__`: rejected; mutating a
    process-global stream across threads while Textual holds `redirect_stdout` risks dangling
    `_PrintCapture` fallbacks on mid-run exit.
  - Relying solely on `extract_ratings()` regexes without hardening `ensure_ratings_block()`:
    rejected; conflicts with Decision 0003, which prefers repairing the structured `<ratings>` block
    in the report file itself.
- Consequences: T-017, T-060, T-061. 413 tests passing (`tests/test_tui_app.py`,
  `tests/test_tui_backend.py`); 293-report DB check confirmed zero regressions; live TUI log
  streaming verified by user on 2026-12-06.
- Revisit if: Textual changes `_PrintCapture` / `App._print` internals in a future major release.
