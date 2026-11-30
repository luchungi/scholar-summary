# 0024: EndNote author resolution, OpenReview metadata tier, and report parser

- Status: Accepted
- Date: 2026-11-30
- Context: EndNote exports for OpenReview and newer non-arXiv/non-DOI papers imported as
  `%A Unknown Author` with no venue or year. Four root causes: (a) `extract_metadata_from_report`
  matched only `**Authors**:` (colon outside bold), missing 155/273 reports that use `**Authors:**`,
  Markdown tables, or multiline lists, and split parenthetical affiliations/footnotes into bogus
  names; (b) `resolve_paper_metadata` had no OpenReview tier despite 0023's authenticated client
  (noted as deferred in 0023); (c) `query_html_citation_tags` collected `citation_author` and
  `dc.creator` together (duplicating authors) and fed binary PDFs to BeautifulSoup; (d)
  `export-preflight` resolved metadata only for an unused `filename_base`, doubling API traffic
  before `endnote-export`. A read-only audit of the EndNote 21 library found 3 active affected
  records (#451, #453, #456) and 2 already-trashed ones (#480, #482).
- Decisions:
  1. Add an OpenReview API metadata tier (`openreview_client.fetch_metadata`) as Tier 3 of 0007's
     waterfall (after arXiv and Crossref, before local report), returning structured authors,
     venue, year (venue year, else `pdate`/`cdate`/`tcdate`), and canonical `/forum` URL without
     downloading the PDF. Anonymous/empty authors fall through to the local report.
  2. Parse `Authors`/`Author(s)`, `Venue`/`Journal`, and `Year` in `extract_metadata_from_report`
     across all 4 report layouts (colon outside/inside bold, Markdown tables, multiline bullets,
     next-line comma lists), stripping parentheticals, `, corresponding author`, and footnote
     markers while preserving 0022's `[W1]` exclusion. Add a 4-bullet template to `agent.py`'s
     `### 1. Paper Metadata` prompt for future reviews.
  3. Omit `%A` when no real authors resolve (removing `"Unknown Author"`, which EndNote inverted
     to `Author, Unknown`); filenames fall back to `Paper_{Year}_{Title}`. Emit Crossref corporate
     `name` authors with a trailing comma (`Org,`).
  4. Keep 0007's tier order (APIs -> local report -> HTML meta tags). In `query_html_citation_tags`,
     skip non-HTML `Content-Type`, prefer `citation_author` over `dc.creator` with deduplication,
     and chain HTML-discovered DOIs back to Crossref.
  5. Drop the unused `resolve_paper_metadata` call from `POST /api/reports/export-preflight`, and
     retry once on arXiv HTTP 429/503 before falling back to the report parser.
  6. Fix the 3 active EndNote library entries (plus the 2 trashed ones) via a staged clean re-import
     batch rather than mutating EndNote's SQLite database (`sdb.eni`) directly (consistent with
     0009's forward-only policy; `sdb.eni` sits in Google Drive alongside triggers, term tables,
     sync tables, and a 201 MB `pdb.eni` index).
- Alternatives considered:
  - Relying on the local report parser alone for OpenReview: rejected; misses legacy reports
    without a metadata section (e.g. #26) and keeps noisy LLM prose in `%B` instead of clean venue
    strings from the API.
  - Emitting `%A Unknown Author,` with a trailing comma: rejected in favour of a blank Author field
    that is immediately visible for manual fill.
  - Moving HTML meta tags before local report: rejected; adds slow/bot-blocked web scrapes on every
    non-arXiv export.
  - Patching `sdb.eni` directly via SQLite: rejected; risks corrupting EndNote's internal indexes
    and Google Drive sync for 3 records that have no notes, ratings, or group memberships.
- Consequences: T-053 (done), T-054 (user re-import of staged batch). Extends 0007 and 0023.
- Revisit if: OpenReview restricts note metadata on its API, or reports introduce a new metadata
  layout.
