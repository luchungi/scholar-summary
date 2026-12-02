# 0025: EndNote export goes through the EndNote repo's importer; fields follow Google Scholar

- Status: Accepted
- Date: 2026-12-02
- Context: The one-click export (0008) opened a .enw in EndNote: no duplicate check, no backup,
  no Label (no app-exported record had one). Google Scholar .enw files go through ../EndNote's
  importer (EndNote XML via AppleScript, title duplicate check, backup, PDF copy, Label). Field
  differences against the library: arXiv %J carried vN (42 records) where Scholar has none (702);
  conference papers were "Conference Paper", which BibTeX Export has no template for (exported
  #2261 → @misc, #2299 Conference Proceedings → @inproceedings, checked 2026-12-02); OpenReview
  venues read "NeurIPS 2026 poster". export.arxiv.org/api answers 403 since 2026-12-02, which left
  a bare "arXiv preprint" in %J.
- Decision:
  1. The export stages one .enw + PDF per paper (no %>, no citations_all.enw, `_2` on name
     clashes) and runs `endnote_utils import run --folder --assign` with the exact pairs, then
     `import trash` for verified rows. Duplicates are skipped and reported. On failure: error
     shown, folder kept, no fallback to double-click. ENDNOTE_UTILS_DIR defaults to ../EndNote.
  2. arXiv %J = `arXiv preprint arXiv:<id>` without version; the version stays in %U.
     Supersedes 0010.1. Existing versioned records are left alone.
  3. arXiv metadata falls back to OAI-PMH (arXivRaw) when the Atom API refuses; if both fail,
     the ID from the URL still fills %J.
  4. Conference papers → Conference Proceedings + %B (Crossref proceedings-article,
     openreview.net, dl.acm.org). Supersedes 0009.5's "Conference Paper".
  5. OpenReview venues map through `openreview_venues`: NeurIPS → Journal Article, %J "Advances
     in Neural Information Processing Systems"; ICLR/ICML → Conference Proceedings, full name;
     TMLR → Journal Article; Submitted/Withdrawn/Rejected → Unpublished Work, no venue;
     workshops kept as written; other venues lose poster/oral/spotlight.
  6. endnote_types = the importer's 17 REF_TYPE_IDS names; Crossref dataset/standard → Generic.
  7. %I and %@ not written (ISSN is stripped by the BibTeX converter; Scholar's publishers are
     noisy); %U and %R kept although Scholar omits them.
- Alternatives considered:
  - Keep double-click and fill Labels afterwards: rejected; still no duplicate check or backup.
  - Stage into ~/Downloads for a manual menu-bar import: rejected; no longer one click.
  - Attach a new PDF to an existing duplicate: rejected; writes to existing records (ratings.Guard).
  - Extend the importer for Dataset/Standard: rejected; each XML code needs a scratch-library test.
  - Normalise curly quotes in exported titles to fix the duplicate miss: rejected; misses the
    curly titles already in the library (T-056 fixes the importer instead).
- Consequences: T-055..T-059. Live test 2026-12-02: #2303 (arXiv) and #2304 (OpenReview)
  imported with Label and PDF; the duplicate check missed #2301 vs #2302 (’ vs ', T-056).
  The importer's type list is copied into tests/test_citation_service.py (IMPORTER_TYPES).
- Revisit if: the importer's REF_TYPE_IDS changes, or BibTeX Export gains a Conference Paper
  template.
