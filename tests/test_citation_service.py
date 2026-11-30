"""
Tests for the EndNote .enw export path (decisions 0009 and 0010).

All tests here are offline: they exercise the reference-type resolver, the reference
rules schema and the .enw serializer, none of which touch the network.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

import citation_service as cs


@pytest.fixture(autouse=True)
def _clear_rules_cache():
    """Each test reads the real url/reference_rules.json from a clean cache."""
    cs._REFERENCE_RULES_CACHE = None
    yield
    cs._REFERENCE_RULES_CACHE = None


# --- the reference rules schema itself ---

def test_reference_rules_file_loads():
    rules = cs.load_reference_rules()
    assert rules.get("endnote_types"), "endnote_types vocabulary must be present"
    assert rules.get("default_type") in rules["endnote_types"]


def test_every_mapped_type_is_a_valid_endnote_type():
    """
    The invariant that the 'Preprint' bug (DE-003) violated: every reference type the
    exporter can emit must exist in EndNote's vocabulary, or EndNote silently
    substitutes its own default.
    """
    rules = cs.load_reference_rules()
    vocabulary = set(rules["endnote_types"])

    for crossref_type, endnote_type in rules["crossref_type_map"].items():
        assert endnote_type in vocabulary, f"crossref_type_map[{crossref_type}]"

    for host, entry in rules["host_overrides"].items():
        if entry.get("ref_type"):
            assert entry["ref_type"] in vocabulary, f"host_overrides[{host}]"

    for host, entry in rules["preprint_venues"].items():
        if entry.get("ref_type"):
            assert entry["ref_type"] in vocabulary, f"preprint_venues[{host}]"

    for key in ("periodical_types", "secondary_title_types"):
        for endnote_type in rules.get(key, []):
            assert endnote_type in vocabulary, f"{key}: {endnote_type}"


def test_preprint_is_not_a_valid_endnote_type():
    """Guards the specific regression: 'Preprint' is not in EndNote 21's vocabulary."""
    assert "Preprint" not in cs.load_reference_rules()["endnote_types"]


# --- type validation ---

def test_validate_rejects_unknown_type_and_falls_back(capsys):
    assert cs.validate_ref_type("Preprint") == "Journal Article"
    assert "not in the EndNote reference type vocabulary" in capsys.readouterr().out


def test_validate_passes_known_types_through():
    for known in ("Journal Article", "Conference Paper", "Thesis", "Report"):
        assert cs.validate_ref_type(known) == known


def test_validate_handles_empty_input():
    assert cs.validate_ref_type(None) == "Journal Article"
    assert cs.validate_ref_type("   ") == "Journal Article"


# --- crossref type mapping ---

def test_crossref_posted_content_is_not_conference_proceedings():
    """Preprints came back from Crossref as 'Conference Proceedings' before 0009."""
    assert cs.map_crossref_type("posted-content") == "Journal Article"


@pytest.mark.parametrize("crossref_type,expected", [
    ("journal-article", "Journal Article"),
    ("proceedings-article", "Conference Paper"),
    ("dissertation", "Thesis"),
    ("book-chapter", "Book Section"),
    ("report", "Report"),
])
def test_crossref_type_map(crossref_type, expected):
    assert cs.map_crossref_type(crossref_type) == expected


def test_unknown_crossref_type_falls_back_to_default():
    assert cs.map_crossref_type("component") == "Journal Article"
    assert cs.map_crossref_type(None) == "Journal Article"


# --- host lookup ---

def test_host_lookup_matches_parent_domain():
    """'search.proquest.com' must match the 'proquest.com' override entry."""
    rules = cs.load_reference_rules()
    entry = cs.lookup_host_entry(rules["host_overrides"], "https://search.proquest.com/x/1")
    assert entry and entry["ref_type"] == "Thesis"


def test_host_lookup_strips_www():
    rules = cs.load_reference_rules()
    entry = cs.lookup_host_entry(rules["preprint_venues"], "https://www.researchsquare.com/article/rs-1")
    assert entry and entry["label"] == "Research Square"


def test_host_lookup_returns_none_for_unknown_host():
    rules = cs.load_reference_rules()
    assert cs.lookup_host_entry(rules["host_overrides"], "https://example.com/paper") is None


# --- preprint journal strings ---

def test_arxiv_journal_string_keeps_version():
    result = cs.build_preprint_journal("https://arxiv.org/abs/2605.15156v2", arxiv_id="2605.15156v2")
    assert result["journal"] == "arXiv preprint arXiv:2605.15156v2"
    assert result["ref_type"] == "Journal Article"


def test_non_arxiv_preprint_uses_doi():
    result = cs.build_preprint_journal(
        "https://www.researchsquare.com/article/rs-9896014/latest.pdf",
        doi="10.21203/rs.3.rs-9896014/v1",
    )
    assert result["journal"] == "Research Square preprint 10.21203/rs.3.rs-9896014/v1"


def test_preprint_without_identifier_falls_back_to_label():
    result = cs.build_preprint_journal("https://biorxiv.org/content/x")
    assert result["journal"] == "bioRxiv preprint"


def test_non_preprint_host_has_no_journal_template():
    assert cs.build_preprint_journal("https://www.nature.com/articles/s41586") is None


# --- finalize_reference_fields ---

def test_openreview_override_applies_when_crossref_absent():
    meta = {"url": "https://openreview.net/forum?id=abc", "ref_type": "Journal Article"}
    assert cs.finalize_reference_fields(meta, meta["url"])["ref_type"] == "Conference Paper"


def test_crossref_type_wins_over_host_override():
    """A Crossref type describes the work; an override is only a venue-wide guess."""
    meta = {
        "url": "https://dl.acm.org/doi/10.1145/1234",
        "ref_type": "Journal Article",
        "source": "crossref",
    }
    assert cs.finalize_reference_fields(meta, meta["url"])["ref_type"] == "Journal Article"


def test_finalize_validates_invalid_type():
    meta = {"url": "https://arxiv.org/abs/2605.15156v2", "ref_type": "Preprint"}
    assert cs.finalize_reference_fields(meta, meta["url"])["ref_type"] == "Journal Article"


def test_finalize_adds_preprint_journal_for_non_arxiv_host():
    meta = {
        "url": "https://www.preprints.org/manuscript/202606.1491",
        "doi": "10.20944/preprints202606.1491.v1",
        "ref_type": "Journal Article",
    }
    out = cs.finalize_reference_fields(meta, meta["url"])
    assert out["journal"] == "Preprints.org preprint 10.20944/preprints202606.1491.v1"


def test_finalize_does_not_overwrite_a_real_journal():
    meta = {
        "url": "https://www.biorxiv.org/content/10.1101/2024.01.01",
        "journal": "Nature Methods",
        "doi": "10.1101/2024.01.01",
        "ref_type": "Journal Article",
    }
    assert cs.finalize_reference_fields(meta, meta["url"])["journal"] == "Nature Methods"


# --- .enw serialization ---

ARXIV_META = {
    "title": "GROMM: Generative Risk-neutral Option Market Models",
    "authors": ["Wiese, Magnus", "Horvath, Blanka"],
    "journal": "arXiv preprint arXiv:2605.15156v2",
    "year": "2026",
    "doi": None,
    "url": "https://arxiv.org/abs/2605.15156v2",
    "abstract": "We propose a generative model for option markets.",
    "ref_type": "Journal Article",
}


def test_enw_omits_abstract_and_research_notes():
    enw = cs.generate_enw_content(ARXIV_META, pdf_local_path="/tmp/Wiese_2026_GROMM.pdf")
    assert "%X" not in enw, "abstract must not be written (decision 0010)"
    assert "%<" not in enw, "research notes must not be written (DE-004)"


def test_enw_attachment_uses_only_the_file_attachment_tag():
    enw = cs.generate_enw_content(ARXIV_META, pdf_local_path="/tmp/Wiese_2026_GROMM.pdf")
    assert "%> /tmp/Wiese_2026_GROMM.pdf" in enw
    assert enw.count("/tmp/Wiese_2026_GROMM.pdf") == 1


def test_enw_journal_article_uses_j_not_b():
    enw = cs.generate_enw_content(ARXIV_META)
    assert "%J arXiv preprint arXiv:2605.15156v2" in enw
    assert "%B" not in enw


def test_enw_conference_paper_uses_b_not_j():
    meta = dict(ARXIV_META, ref_type="Conference Paper", journal="NeurIPS 2026")
    enw = cs.generate_enw_content(meta)
    assert "%B NeurIPS 2026" in enw
    assert "%J" not in enw


def test_enw_invalid_type_is_corrected_in_output():
    enw = cs.generate_enw_content(dict(ARXIV_META, ref_type="Preprint"))
    assert enw.startswith("%0 Journal Article")
    assert "Preprint\n" not in enw


def test_enw_golden_output():
    assert cs.generate_enw_content(ARXIV_META, pdf_local_path="/tmp/Wiese_2026_GROMM.pdf") == (
        "%0 Journal Article\n"
        "%T GROMM: Generative Risk-neutral Option Market Models\n"
        "%A Wiese, Magnus\n"
        "%A Horvath, Blanka\n"
        "%J arXiv preprint arXiv:2605.15156v2\n"
        "%D 2026\n"
        "%U https://arxiv.org/abs/2605.15156v2\n"
        "%> /tmp/Wiese_2026_GROMM.pdf\n"
        "\n"
    )


def test_combined_enw_separates_records_with_a_blank_line():
    combined = cs.generate_combined_enw([ARXIV_META, dict(ARXIV_META, title="Second Paper")])
    assert combined.count("%0 Journal Article") == 2
    assert "\n\n%0" in combined


# --- report fallback parser (all 4 markdown layouts + noise cleanup) ---

def test_report_parser_handles_colon_inside_bold(tmp_path):
    """Qwen's default format places the colon inside bold: '**Authors:** ...'."""
    report = tmp_path / "r.md"
    report.write_text(
        "# Training Agent\n\n"
        "### 1. Paper Metadata\n\n"
        "- **Title:** Training Agent\n"
        "- **Authors:** Yunzhe Qi, Sirui Chen, Jingrui He\n"
        "- **Venue/Journal:** NeurIPS 2026\n"
        "- **Year:** 2026\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert meta["authors"] == ["Qi, Yunzhe", "Chen, Sirui", "He, Jingrui"]
    assert meta["journal"] == "NeurIPS 2026"
    assert meta["year"] == "2026"


def test_report_parser_handles_markdown_table(tmp_path):
    report = tmp_path / "r.md"
    report.write_text(
        "# Table Paper\n\n"
        "### 1. Paper Metadata\n\n"
        "| Field | Value |\n"
        "|---|---|\n"
        "| **Author(s)** | Deependra Singh, Jane Doe |\n"
        "| **Venue / Journal** | Journal of Finance |\n"
        "| **Year** | 2026, from header |\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert meta["authors"] == ["Singh, Deependra", "Doe, Jane"]
    assert meta["journal"] == "Journal of Finance"
    assert meta["year"] == "2026"


def test_report_parser_handles_multiline_bullets_and_corresponding_note(tmp_path):
    report = tmp_path / "r.md"
    report.write_text(
        "# Multiline Paper\n\n"
        "### 1. Paper Metadata\n\n"
        "- **Authors:**  \n"
        "  - Fan Zhang  \n"
        "  - Shiming Fan  \n"
        "  - Hua Wang, corresponding author  \n"
        "- **Affiliation(s):**  \n"
        "  - Some University\n"
        "- **Year:** 2026\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert meta["authors"] == ["Zhang, Fan", "Fan, Shiming", "Wang, Hua"]
    assert meta["year"] == "2026"


def test_report_parser_handles_next_line_comma_list(tmp_path):
    report = tmp_path / "r.md"
    report.write_text(
        "# Nuwa\n\n"
        "### 1. Paper Metadata\n\n"
        "**Authors:**  \n"
        "Fanda Fan, Yuxuan Yang, Xiaorui Wang\n\n"
        "**Affiliations:**  \n"
        "- Chinese Academy of Sciences\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert meta["authors"] == ["Fan, Fanda", "Yang, Yuxuan", "Wang, Xiaorui"]


def test_report_parser_strips_parenthetical_affiliations_footnotes_and_et_al(tmp_path):
    report = tmp_path / "r.md"
    report.write_text(
        "# Noisy Authors\n\n"
        "### 1. Paper Metadata\n\n"
        "- **Authors:** Jin Ma (Department of Mathematics, University of Southern California), "
        "Boming Yang\\*, Weiyang Ding (corresponding author), Hua Wang¹, "
        "et al. (DeepSeek-AI and Tsinghua University)\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert meta["authors"] == ["Ma, Jin", "Yang, Boming", "Ding, Weiyang", "Wang, Hua"]


def test_report_parser_rejects_unknown_and_web_marked_fields_across_layouts(tmp_path):
    report = tmp_path / "r.md"
    report.write_text(
        "# Web Marked\n\n"
        "### 1. Paper Metadata\n\n"
        "- **Authors:**\n"
        "  - Alice Smith\n"
        "  - Bob Jones [W1]\n"
        "- **Venue:** Unknown — not stated in text\n"
        "- **Year:** 2025 [W2]\n",
        encoding="utf-8",
    )
    meta = cs.extract_metadata_from_report(str(report))
    assert "authors" not in meta
    assert "journal" not in meta
    assert "year" not in meta


# --- missing-author & corporate-author policy ---

def test_missing_authors_omits_percent_a_and_uses_paper_filename(tmp_path, monkeypatch):
    """Unresolvable authors stay empty rather than fabricating 'Unknown Author'."""
    report = tmp_path / "r.md"
    report.write_text("# Mystery Paper\n\n### 1. Paper Metadata\n\n- **Authors:** Unknown\n- **Year:** 2026\n")
    monkeypatch.setattr(cs, "query_html_citation_tags", lambda url: {})

    meta = cs.resolve_paper_metadata("https://example.org/mystery", "Mystery Paper", str(report))
    assert meta["authors"] == []
    assert cs.get_academic_filename_base(meta) == "Paper_2026_Mystery_Paper"
    enw = cs.generate_enw_content(meta)
    assert "%A" not in enw
    assert "Unknown Author" not in enw


def test_crossref_corporate_author_uses_trailing_comma(monkeypatch):
    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "message": {
                    "title": ["Higgs Measurement"],
                    "author": [
                        {"family": "Wiese", "given": "Magnus"},
                        {"name": "The ATLAS Collaboration"},
                    ],
                    "container-title": ["Nature"],
                    "published": {"date-parts": [[2026]]},
                    "type": "journal-article",
                }
            }

    monkeypatch.setattr(cs.requests, "get", lambda *a, **kw: FakeResp())
    meta = cs.query_crossref_full("10.1038/example")
    assert meta["authors"] == ["Wiese, Magnus", "The ATLAS Collaboration,"]


# --- HTML meta-tag scraper & DOI chaining ---

def test_html_scraper_does_not_duplicate_citation_and_dc_authors(monkeypatch):
    html = (
        '<html><head>'
        '<meta name="citation_author" content="Alice Smith">'
        '<meta name="citation_author" content="Bob Jones">'
        '<meta name="dc.creator" content="Alice Smith">'
        '<meta name="dc.creator" content="Bob Jones">'
        '<meta name="citation_journal_title" content="Scientific Reports">'
        '<meta name="citation_doi" content="10.1038/s41598-026-00001-0">'
        '</head></html>'
    )

    class FakeResp:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = html

    monkeypatch.setattr(cs.requests, "get", lambda *a, **kw: FakeResp())
    meta = cs.query_html_citation_tags("https://www.nature.com/articles/s41598-026-00001-0")
    assert meta["authors"] == ["Smith, Alice", "Jones, Bob"]
    assert meta["doi"] == "10.1038/s41598-026-00001-0"


def test_html_scraper_skips_binary_pdf_response(monkeypatch):
    class FakePdfResp:
        status_code = 200
        headers = {"Content-Type": "application/pdf"}
        text = "%PDF-1.7 binary..."

    monkeypatch.setattr(cs.requests, "get", lambda *a, **kw: FakePdfResp())
    assert cs.query_html_citation_tags("https://example.org/paper.pdf") == {}


def test_resolve_chains_html_discovered_doi_to_crossref(monkeypatch):
    monkeypatch.setattr(cs, "query_html_citation_tags", lambda url: {
        "authors": ["Smith, Alice"],
        "doi": "10.1038/s41598-026-00001-0",
    })
    crossref_calls = []

    def fake_crossref(doi):
        crossref_calls.append(doi)
        return {
            "title": "Structured Nature Paper",
            "authors": ["Smith, Alice", "Jones, Bob"],
            "journal": "Scientific Reports",
            "year": "2026",
            "volume": "16",
            "pages": "1-12",
            "doi": doi,
            "ref_type": "Journal Article",
            "source": "crossref",
        }

    monkeypatch.setattr(cs, "query_crossref_full", fake_crossref)
    meta = cs.resolve_paper_metadata("https://www.nature.com/articles/s41598-026-00001-0", "Nature Paper")
    assert crossref_calls == ["10.1038/s41598-026-00001-0"]
    assert meta["authors"] == ["Smith, Alice", "Jones, Bob"]
    assert meta["journal"] == "Scientific Reports"
    assert meta["volume"] == "16"


# --- arXiv retry & OpenReview waterfall ---

def test_arxiv_retries_once_on_429(monkeypatch):
    atom_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<feed xmlns="http://www.w3.org/2005/Atom">'
        b'<entry>'
        b'<id>http://arxiv.org/abs/2611.00001v1</id>'
        b'<title>Retry Paper</title>'
        b'<summary>Summary</summary>'
        b'<published>2026-11-01T00:00:00Z</published>'
        b'<author><name>Jane Doe</name></author>'
        b'</entry></feed>'
    )
    responses = [
        type("R", (), {"status_code": 429, "content": b""})(),
        type("R", (), {"status_code": 200, "content": atom_xml})(),
    ]
    monkeypatch.setattr(cs, "ARXIV_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(cs.requests, "get", lambda *a, **kw: responses.pop(0))

    meta = cs.query_arxiv_full("2611.00001")
    assert meta is not None
    assert meta["authors"] == ["Doe, Jane"]
    assert meta["year"] == "2026"


def test_resolve_uses_openreview_api_and_falls_back_when_anonymous(tmp_path, monkeypatch):
    report = tmp_path / "r.md"
    report.write_text(
        "# OpenReview Paper\n\n"
        "### 1. Paper Metadata\n\n"
        "- **Authors:** Report Author\n"
        "- **Venue:** NeurIPS 2026\n"
        "- **Year:** 2026\n",
        encoding="utf-8",
    )

    # Case 1: OpenReview API returns structured authors + venue + year -> wins over report
    monkeypatch.setattr(cs.openreview_client, "can_fetch", lambda url: True)
    monkeypatch.setattr(cs.openreview_client, "fetch_metadata", lambda url: {
        "title": "API Title",
        "authors": ["Yunzhe Qi", "Jingrui He"],
        "journal": "NeurIPS 2026",
        "year": "2026",
        "url": "https://openreview.net/forum?id=AgveNA7n1G",
        "source": "openreview",
    })
    meta = cs.resolve_paper_metadata("https://openreview.net/pdf?id=AgveNA7n1G", "Old", str(report))
    assert meta["authors"] == ["Qi, Yunzhe", "He, Jingrui"]
    assert meta["journal"] == "NeurIPS 2026"
    assert meta["ref_type"] == "Conference Paper"

    # Case 2: OpenReview API returns empty authors (anonymous submission) -> falls through to report
    monkeypatch.setattr(cs.openreview_client, "fetch_metadata", lambda url: {
        "title": "API Title",
        "authors": [],
        "journal": "NeurIPS 2026",
        "year": "2026",
        "url": "https://openreview.net/forum?id=AgveNA7n1G",
        "source": "openreview",
    })
    meta_anon = cs.resolve_paper_metadata("https://openreview.net/pdf?id=AgveNA7n1G", "Old", str(report))
    assert meta_anon["authors"] == ["Author, Report"]
    assert meta_anon["journal"] == "NeurIPS 2026"

