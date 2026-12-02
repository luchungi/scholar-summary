import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup

import academic_api
import config
import openreview_client

# Delay before a single retry when arXiv rate-limits or transiently rejects a batch export.
ARXIV_RETRY_DELAY_SECONDS = 3.0

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
}

REFERENCE_RULES_PATH = Path(config.REFERENCE_RULES_PATH)

_REFERENCE_RULES_CACHE: Optional[Dict[str, Any]] = None

# Used only when url/reference_rules.json is missing or unreadable, so that an export
# still produces a reference type EndNote recognizes instead of silently defaulting.
_FALLBACK_DEFAULT_TYPE = "Journal Article"

def load_reference_rules() -> Dict[str, Any]:
    """
    Loads the EndNote reference rules schema (type vocabulary, Crossref type map, host
    overrides, preprint journal templates). Cached after the first read.
    """
    global _REFERENCE_RULES_CACHE
    if _REFERENCE_RULES_CACHE is not None:
        return _REFERENCE_RULES_CACHE

    rules: Dict[str, Any] = {}
    if REFERENCE_RULES_PATH.exists():
        try:
            with open(REFERENCE_RULES_PATH, "r", encoding="utf-8") as f:
                rules = json.load(f)
        except Exception as e:
            print(f"[-] Error loading reference rules from {REFERENCE_RULES_PATH}: {e}")
    else:
        print(f"[-] Reference rules not found at {REFERENCE_RULES_PATH}; using defaults")

    _REFERENCE_RULES_CACHE = rules
    return rules

def normalize_host(url: str) -> str:
    """
    Extracts the lowercase host from a URL, dropping a leading 'www.'.
    Mirrors the domain convention used for url/rules.json in pdf_service.
    """
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host

def lookup_host_entry(mapping: Dict[str, Any], url: str) -> Optional[Dict[str, Any]]:
    """
    Finds the entry for a URL's host, trying the exact host first and then progressively
    broader parent domains, so 'search.proquest.com' matches a 'proquest.com' entry.
    """
    if not mapping:
        return None
    host = normalize_host(url)
    while host:
        if host in mapping:
            return mapping[host]
        if "." not in host:
            return None
        host = host.split(".", 1)[1]
    return None

def validate_ref_type(ref_type: Optional[str], context: str = "") -> str:
    """
    Returns ref_type if EndNote recognizes it, otherwise the configured default.

    EndNote does not reject an unknown %0 value: its import filter silently substitutes
    its own default, which is how arXiv preprints ended up filed as "Book" (DE-003).
    So an unknown value is logged loudly and replaced here instead.
    """
    rules = load_reference_rules()
    default_type = rules.get("default_type") or _FALLBACK_DEFAULT_TYPE
    vocabulary = rules.get("endnote_types") or []

    candidate = (ref_type or "").strip()
    if not candidate:
        return default_type
    if not vocabulary or candidate in vocabulary:
        return candidate

    suffix = f" ({context})" if context else ""
    print(
        f"[!] ref_type '{candidate}' is not in the EndNote reference type vocabulary"
        f" -> falling back to '{default_type}'{suffix}"
    )
    return default_type

def map_crossref_type(crossref_type: Optional[str]) -> str:
    """
    Maps a Crossref work type onto an EndNote reference type.
    """
    rules = load_reference_rules()
    type_map = rules.get("crossref_type_map") or {}
    default_type = rules.get("default_type") or _FALLBACK_DEFAULT_TYPE
    return type_map.get((crossref_type or "").strip().lower(), default_type)

_ARXIV_VERSION_RE = re.compile(r"v\d+$", re.IGNORECASE)


def strip_arxiv_version(arxiv_id: str) -> str:
    """'2611.30804v1' -> '2611.30804'; 'math/0601001v2' -> 'math/0601001'; unversioned IDs pass through."""
    return _ARXIV_VERSION_RE.sub("", (arxiv_id or "").strip())


def build_preprint_journal(url: str, arxiv_id: Optional[str] = None,
                           doi: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Builds the journal string for an unpublished preprint, e.g.
    'arXiv preprint arXiv:2605.15156' or 'Research Square preprint 10.21203/...'.

    Returns {"journal": str, "ref_type": str} for a known preprint host, else None.
    The identifier is omitted (leaving just the venue label) when neither an arXiv ID
    nor a DOI is available.
    """
    rules = load_reference_rules()
    entry = lookup_host_entry(rules.get("preprint_venues") or {}, url)
    if not entry:
        return None

    label = entry.get("label") or normalize_host(url)
    template = entry.get("journal_template") or f"{label} preprint"
    # The arXiv journal string carries the bare ID, without the vN suffix, matching
    # Google Scholar's 'arXiv preprint arXiv:2509.05107' (decision 0025, superseding
    # 0010.1). The reviewed revision is still recorded in %U (https://arxiv.org/abs/<id>vN).
    identifier = strip_arxiv_version(arxiv_id) if arxiv_id else doi
    if identifier:
        journal = template.format(id=identifier, doi=identifier, label=label)
    else:
        journal = f"{label} preprint"

    return {"journal": journal, "ref_type": entry.get("ref_type")}

# Footnote / correspondence markers that frequently cling to author names in paper text
# (e.g. "Boming Yang\*", "Hua Wang¹", "Alice Smith†").
_AUTHOR_FOOTNOTE_RE = re.compile(r"(?:\\\*|[*†‡§¶¹²³⁴⁵⁶⁷⁸⁹⁰]+)")

# Trailing or standalone role notes attached to author names in LLM-extracted lists.
_CORRESPONDING_NOTE_RE = re.compile(r"(?:,\s*|\s+)corresponding\s+author\b.*$", re.IGNORECASE)

# Placeholder values that must never be exported as real authors or venues.
_PLACEHOLDER_AUTHOR_RE = re.compile(
    r"^(?:unknown(?:\s+authors?)?|anonymous(?:\s+authors?)?|n/a|none|et\s+al\.?|"
    r"and\s+others|others|not\s+(?:stated|specified|available)|corresponding\s+author)$",
    re.IGNORECASE,
)


def _strip_parentheticals(text: str) -> str:
    """
    Removes parenthetical annotations such as affiliations or roles from a raw author
    string before splitting on commas, so '(Dept. of Math, USC)' or '(corresponding author)'
    cannot turn into bogus author entries.
    """
    cleaned = text
    # Iteratively strip innermost balanced (...) groups to handle nested parentheses.
    while True:
        updated = re.sub(r"\([^()]*\)", "", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    # Also drop a trailing unclosed parenthesis if a line was truncated mid-affiliation.
    cleaned = re.sub(r"\([^()]*$", "", cleaned)
    return cleaned


def _clean_author_token(raw: str) -> str:
    """
    Strips markdown emphasis, footnote symbols, and trailing 'corresponding author' notes
    from a single author string. Returns '' for placeholder/non-author tokens.
    """
    cleaned = raw.replace("`", "")
    cleaned = _AUTHOR_FOOTNOTE_RE.sub("", cleaned)
    cleaned = _CORRESPONDING_NOTE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n,.;:-")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if _PLACEHOLDER_AUTHOR_RE.match(cleaned) or lower.startswith(("unknown", "anonymous")):
        return ""
    return cleaned


def format_author_name(name: str) -> str:
    """
    Normalizes an author name into 'Lastname, Firstname' format for EndNote.
    Examples:
      'Magnus Wiese' -> 'Wiese, Magnus'
      'Wiese, Magnus' -> 'Wiese, Magnus'
      'Blanka Horvath' -> 'Horvath, Blanka'
      'K. Jarrod Millman' -> 'Millman, K. Jarrod'
      'Stéfan J. van der Walt' -> 'van der Walt, Stéfan J.'
    """
    # Strip stray footnote markers (e.g. 'Boming Yang\*' -> 'Boming Yang') while
    # preserving any intentional trailing comma used for corporate authors.
    name = _AUTHOR_FOOTNOTE_RE.sub("", name or "")
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        return ""
    if "," in name:
        return name
        
    parts = name.split()
    if len(parts) == 1:
        return parts[0]
        
    # Check for suffix like Jr, III, etc.
    if parts[-1].lower() in ("jr", "jr.", "ii", "iii", "iv", "sr", "sr.") and len(parts) > 2:
        return f"{parts[-2]} {parts[-1]}, {' '.join(parts[:-2])}"
        
    # Check for surname particles like 'van', 'von', 'de', 'der', 'van der', 'da'
    particles = {"van", "von", "de", "der", "da", "di", "del", "della", "du", "la", "le"}
    if len(parts) >= 3 and parts[-2].lower() in particles:
        if len(parts) >= 4 and parts[-3].lower() in particles:
            # e.g., 'van der Walt'
            surname = " ".join(parts[-3:])
            given = " ".join(parts[:-3])
            return f"{surname}, {given}"
        surname = " ".join(parts[-2:])
        given = " ".join(parts[:-2])
        return f"{surname}, {given}"

    return f"{parts[-1]}, {' '.join(parts[:-1])}"

def clean_title_for_filename(title: str, max_words: int = 6) -> str:
    """
    Sanitizes title into a short, safe string for filenames.
    """
    # Remove leading '# ' or other markdown
    clean = re.sub(r'^[#\s]+', '', title).strip()
    # Replace non-alphanumeric with spaces
    words = re.findall(r'[a-zA-Z0-9]+', clean)
    if not words:
        return "Paper"
    selected = words[:max_words]
    return "_".join(selected)

def get_academic_filename_base(metadata: Dict[str, Any]) -> str:
    """
    Generates academic standard filename base: {Author}_{Year}_{ShortTitle}
    Example: 'Wiese_2026_GROMM_Generative_Risk_neutral_Option_Market'
    """
    authors = metadata.get("authors", [])
    if authors:
        first_author = authors[0]
        # Extract surname (before comma or last word)
        if "," in first_author:
            surname = first_author.split(",")[0].strip()
        else:
            surname = first_author.split()[-1]
        author_part = re.sub(r'[^a-zA-Z0-9]', '', surname) or "Author"
    else:
        author_part = "Paper"

    year = str(metadata.get("year") or "").strip()
    if not re.match(r'^\d{4}$', year):
        # Look for 4 digits in year string
        m = re.search(r'\b(19\d\d|20\d\d)\b', year)
        year_part = m.group(1) if m else "UnknownYear"
    else:
        year_part = year

    title_part = clean_title_for_filename(metadata.get("title", "Paper"))
    return f"{author_part}_{year_part}_{title_part}"

WEB_MARKER_RE = re.compile(r'\[W\d{1,2}\]')

# Matches the start of any metadata label line (used to detect where a multiline field ends).
_ANY_LABEL_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s+)?\*\*[^*\n]{1,40}\*\*\s*:|^\s*(?:[-*•]\s+)?\*\*[^*\n]{1,40}:\*\*",
    re.IGNORECASE,
)


def _extract_metadata_section(content: str) -> str:
    """
    Returns the '### 1. Paper Metadata' block if present, otherwise the full report text.
    Scoping to section 1 avoids false matches on bolded words later in the review body.
    """
    m = re.search(
        r"^#{2,3}\s*1\.\s*Paper\s+Metadata\b[^\n]*\n([\s\S]*?)(?=^#{2,3}\s|\n---\s*$|\Z)",
        content,
        re.IGNORECASE | re.MULTILINE,
    )
    return m.group(1) if m else content


def _extract_report_field_lines(section: str, label_pattern: str) -> Optional[List[str]]:
    """
    Extracts the raw value line(s) for a metadata field from a report's Paper Metadata
    section across all four markdown layouts produced by local LLMs:
      1. Inline bold (colon outside or inside): '- **Authors**: ...' or '- **Authors:** ...'
      2. Markdown table row: '| **Authors** | ... |' or '| Author(s) | ... |'
      3. Multiline nested bullets under a label: '- **Authors:**\\n  - Name 1\\n  - Name 2'
      4. Label on one line with values on the next line: '**Authors:**\\nName 1, Name 2'

    Returns a list of raw value strings (one per line/item), or None if the field is absent.
    """
    table_re = re.compile(
        rf"^\s*\|\s*(?:\*\*)?\s*(?:{label_pattern})\s*:?\s*(?:\*\*)?\s*:?\s*\|\s*([^|\n]+?)\s*\|?\s*$",
        re.IGNORECASE,
    )
    # Accepts '**Label:** value', '**Label**: value', and plain 'Label: value', with optional bullet.
    label_re = re.compile(
        rf"^\s*(?:[-*•]\s+)?(?:\*\*\s*(?:{label_pattern})\s*(?::\s*\*\*|\*\*\s*:)|(?:{label_pattern})\s*:)\s*(.*)$",
        re.IGNORECASE,
    )

    lines = section.splitlines()
    for idx, line in enumerate(lines):
        # Layout 2: Markdown table row
        tm = table_re.match(line)
        if tm:
            val = tm.group(1).strip()
            return [val] if val else None

        # Layouts 1, 3, 4: Bullet or plain label line
        lm = label_re.match(line)
        if not lm:
            continue

        inline_val = lm.group(1).strip()
        if inline_val:
            return [inline_val]

        # Layouts 3 & 4: Value continues on subsequent indented/bulleted or next lines
        collected: List[str] = []
        for next_line in lines[idx + 1:]:
            stripped = next_line.strip()
            if not stripped:
                # Allow a single blank line before the list starts, but stop once items exist.
                if collected:
                    break
                continue
            if stripped.startswith("#") or stripped == "---" or _ANY_LABEL_LINE_RE.match(next_line):
                break
            item = re.sub(r"^\s*[-*•]\s+", "", next_line).strip()
            if item:
                collected.append(item)
        return collected if collected else None

    return None


def _parse_report_authors(raw_lines: List[str]) -> List[str]:
    """
    Converts raw author line(s) extracted from a markdown report into normalized
    'Lastname, Firstname' strings, stripping affiliations, footnote markers, and
    correspondence notes while enforcing decision 0022's [W1] exclusion.
    """
    # Decision 0022: never export metadata sourced from web search ([W1] etc.).
    if any(WEB_MARKER_RE.search(line) for line in raw_lines):
        return []

    authors: List[str] = []
    seen = set()
    for line in raw_lines:
        # Remove parentheticals like '(Dept. of Math, USC)' or '(corresponding author)'
        # BEFORE splitting on commas so internal commas never create fake authors.
        cleaned_line = _strip_parentheticals(line)
        # Also remove ', corresponding author' before splitting on commas so a bullet like
        # '- Hua Wang, corresponding author' stays a single author token.
        cleaned_line = _CORRESPONDING_NOTE_RE.sub("", cleaned_line)

        parts = re.split(r"[,;]|\band\b|&", cleaned_line)
        for part in parts:
            token = _clean_author_token(part)
            if not token:
                continue
            formatted = format_author_name(token)
            key = formatted.lower()
            if formatted and key not in seen:
                seen.add(key)
                authors.append(formatted)
    return authors


def extract_metadata_from_report(report_path: str) -> Dict[str, Any]:
    """
    Fallback parser that extracts metadata from the locally generated markdown report.
    """
    data: Dict[str, Any] = {}
    path = Path(report_path)
    if not path.exists():
        return data

    try:
        content = path.read_text(encoding="utf-8")
        
        # 1. Title
        title_m = re.search(r'^#\s+(.+)$', content, re.MULTILINE)
        if title_m:
            data["title"] = title_m.group(1).strip()
            
        # 2. URL
        url_m = re.search(r'\*\*Link\*\*:\s*\[?([^\s\]\)]+)', content)
        if url_m:
            data["url"] = url_m.group(1).strip()

        meta_section = _extract_metadata_section(content)

        # 3. Authors
        author_lines = _extract_report_field_lines(meta_section, r"Authors?|Author\(s\)")
        if author_lines:
            author_list = _parse_report_authors(author_lines)
            if author_list:
                data["authors"] = author_list

        # 4. Venue/Journal
        venue_lines = _extract_report_field_lines(meta_section, r"Venue(?:\s*/\s*Journal)?|Journal")
        if venue_lines and not any(WEB_MARKER_RE.search(line) for line in venue_lines):
            venue = " ".join(venue_lines).strip().replace("*", "").replace("`", "")
            venue = re.sub(r"\s+", " ", venue).strip()
            if venue and "unknown" not in venue.lower() and not re.match(
                r"^(?:n/a|none|not\s+(?:stated|specified|available))\b", venue, re.IGNORECASE
            ):
                data["journal"] = venue

        # 5. Year
        year_lines = _extract_report_field_lines(meta_section, r"Year")
        if year_lines and not any(WEB_MARKER_RE.search(line) for line in year_lines):
            ym = re.search(r'\b(19\d\d|20\d\d)\b', " ".join(year_lines))
            if ym:
                data["year"] = ym.group(1)

        # 6. Abstract / Summary snippet
        ideas_m = re.search(r'###\s*4\.\s*Key High-Level Ideas[\s\S]*?(?=###|\Z)', content, re.IGNORECASE)
        if ideas_m:
            # Strip markdown formatting
            text = ideas_m.group(0).strip()
            text = re.sub(r'#+\s*', '', text)
            text = WEB_MARKER_RE.sub('', text)
            text = " ".join(text.split()[:150]) # First 150 words
            data["abstract"] = text

    except Exception as e:
        print(f"[-] Error extracting metadata from report {report_path}: {e}")

    return data

def query_crossref_full(doi: str) -> Optional[Dict[str, Any]]:
    """
    Fetches comprehensive bibliographic metadata for a DOI from Crossref.
    """
    clean_doi = academic_api.extract_doi_from_url(doi) or doi
    url = f"https://api.crossref.org/works/{clean_doi}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            work = resp.json().get("message", {})
            title_list = work.get("title", [])
            title = title_list[0] if title_list else None
            
            authors = []
            for a in work.get("author", []):
                family = a.get("family", "").strip()
                given = a.get("given", "").strip()
                if family and given:
                    authors.append(f"{family}, {given}")
                elif family:
                    authors.append(family)
                elif a.get("name"):
                    # Crossref uses 'name' (without family/given) for corporate or consortium
                    # authors; a trailing comma tells EndNote to keep the name literal.
                    org = a.get("name").strip().rstrip(",")
                    if org:
                        authors.append(f"{org},")

            container = work.get("container-title", [])
            journal = container[0] if container else None
            
            # Published year
            pub_parts = (
                work.get("published", {}).get("date-parts")
                or work.get("published-print", {}).get("date-parts")
                or work.get("published-online", {}).get("date-parts")
                or [[]]
            )
            year = str(pub_parts[0][0]) if pub_parts[0] else None

            # Abstract
            abstract = work.get("abstract") or ""
            abstract = re.sub(r'<[^>]+>', '', abstract).strip()

            return {
                "title": title,
                "authors": authors,
                "journal": journal,
                "year": year,
                "volume": work.get("volume"),
                "issue": work.get("issue"),
                "pages": work.get("page"),
                "doi": clean_doi,
                "url": work.get("resource", {}).get("primary", {}).get("URL") or f"https://doi.org/{clean_doi}",
                "abstract": abstract,
                "ref_type": map_crossref_type(work.get("type")),
                "source": "crossref"
            }
    except Exception as e:
        print(f"[-] Crossref query error: {e}")
    return None

# arXiv's Atom API (export.arxiv.org/api/query). Fetched over https: the http URL now only
# answers with a redirect.
ARXIV_API_URL = "https://export.arxiv.org/api/query?id_list={id}"

# arXiv's OAI-PMH endpoint, used when the Atom API refuses the request. Since 2026-12 the
# Atom API answers this machine with HTTP 403 while OAI-PMH still answers (decision 0025).
# The arXivRaw format lists every version, so the versioned ID is still available.
ARXIV_OAI_URL = (
    "https://oaipmh.arxiv.org/oai?verb=GetRecord"
    "&identifier=oai:arXiv.org:{id}&metadataPrefix=arXivRaw"
)


def _build_arxiv_metadata(arxiv_id: str, versioned_id: str, title: Optional[str],
                          authors: List[str], year: Optional[str], doi: Optional[str],
                          journal_ref: Optional[str], abstract: str,
                          pdf_url: Optional[str], source_detail: str) -> Dict[str, Any]:
    """
    Builds the metadata dict for an arXiv paper, whichever arXiv endpoint supplied it.

    journal_ref is arXiv's free-text "where this was published" field. Its presence
    means the preprint was published: it is kept as a signal, and resolve_paper_metadata
    then prefers Crossref for structured fields when a DOI is available (decision 0010).
    Without it, the journal is the preprint string 'arXiv preprint arXiv:<id>'.
    """
    preprint = build_preprint_journal(
        f"https://arxiv.org/abs/{versioned_id}", arxiv_id=versioned_id
    )
    if journal_ref:
        journal = journal_ref
        ref_type = None
    elif preprint:
        journal = preprint["journal"]
        ref_type = preprint["ref_type"]
    else:
        journal = f"arXiv preprint arXiv:{strip_arxiv_version(versioned_id)}"
        ref_type = None

    pdf_url = pdf_url or f"https://arxiv.org/pdf/{arxiv_id}.pdf"
    if pdf_url.startswith("http://"):
        pdf_url = "https://" + pdf_url[7:]

    return {
        "title": title,
        "authors": authors,
        "journal": journal,
        "year": year,
        "doi": doi,
        # The versioned URL records which revision was reviewed and downloaded.
        "url": f"https://arxiv.org/abs/{versioned_id}",
        "pdf_url": pdf_url,
        "abstract": abstract,
        "ref_type": ref_type,
        "arxiv_id": versioned_id,
        "journal_ref": journal_ref,
        "source": "arxiv",
        "arxiv_endpoint": source_detail,
    }


def _get_with_one_retry(url: str) -> requests.Response:
    """GET with a single retry on HTTP 429/503 (transient rate limiting during batch exports)."""
    resp = requests.get(url, headers=HEADERS, timeout=10)
    if resp.status_code in (429, 503):
        if ARXIV_RETRY_DELAY_SECONDS > 0:
            time.sleep(ARXIV_RETRY_DELAY_SECONDS)
        resp = requests.get(url, headers=HEADERS, timeout=10)
    return resp


def _query_arxiv_atom(arxiv_id: str) -> Optional[Dict[str, Any]]:
    """
    Queries arXiv's Atom API. Returns None when the API refuses (e.g. HTTP 403) or has no entry.
    """
    resp = _get_with_one_retry(ARXIV_API_URL.format(id=arxiv_id))
    if resp.status_code != 200:
        print(f"[-] arXiv API returned HTTP {resp.status_code} for {arxiv_id}")
        return None

    root = ET.fromstring(resp.content)
    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    entry = root.find("atom:entry", ns)
    if entry is None:
        return None

    title_el = entry.find("atom:title", ns)
    summary_el = entry.find("atom:summary", ns)
    published_el = entry.find("atom:published", ns)
    journal_ref_el = entry.find("arxiv:journal_ref", ns)
    doi_el = entry.find("arxiv:doi", ns)

    title = " ".join(title_el.text.split()) if title_el is not None and title_el.text else None
    abstract = " ".join(summary_el.text.split()) if summary_el is not None and summary_el.text else ""

    authors = []
    for a in entry.findall("atom:author", ns):
        name_el = a.find("atom:name", ns)
        if name_el is not None and name_el.text:
            authors.append(format_author_name(name_el.text))

    # <published> is the date of v1, which is the year Google Scholar also uses.
    year = None
    if published_el is not None and published_el.text:
        ym = re.search(r'\b(19\d\d|20\d\d)\b', published_el.text)
        if ym:
            year = ym.group(1)

    doi = doi_el.text.strip() if doi_el is not None and doi_el.text else None

    # The Atom <id> is always versioned (http://arxiv.org/abs/2605.15156v2), while Scholar
    # alert URLs are not, so the version is read from the response (decision 0010).
    versioned_id = arxiv_id
    id_el = entry.find("atom:id", ns)
    if id_el is not None and id_el.text:
        id_m = re.search(r'abs/(.+?)\s*$', id_el.text.strip())
        if id_m:
            versioned_id = id_m.group(1)

    journal_ref = (
        journal_ref_el.text.strip()
        if journal_ref_el is not None and journal_ref_el.text
        else None
    )

    pdf_url = None
    for link in entry.findall("atom:link", ns):
        if link.attrib.get("title") == "pdf" or link.attrib.get("type") == "application/pdf":
            pdf_url = link.attrib.get("href")
            break

    return _build_arxiv_metadata(arxiv_id, versioned_id, title, authors, year, doi,
                                 journal_ref, abstract, pdf_url, "atom")


def _split_arxiv_raw_authors(raw: str) -> List[str]:
    """
    Splits arXivRaw's single author string into names.
    'A. Smith, B. Jones and C. Lee (MIT)' -> ['A. Smith', 'B. Jones', 'C. Lee']
    Parenthesised affiliations are removed first so their commas do not split names.
    """
    text = _strip_parentheticals(" ".join((raw or "").split()))
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", text)
    return [p.strip() for p in parts if p and p.strip()]


def _query_arxiv_oai(arxiv_id: str) -> Optional[Dict[str, Any]]:
    """
    Queries arXiv's OAI-PMH endpoint (arXivRaw format), the fallback when the Atom API
    refuses. Gives the same fields: title, authors, v1 date, DOI, journal_ref, abstract,
    and the latest version number.
    """
    base_id = strip_arxiv_version(arxiv_id)
    resp = _get_with_one_retry(ARXIV_OAI_URL.format(id=base_id))
    if resp.status_code != 200:
        print(f"[-] arXiv OAI-PMH returned HTTP {resp.status_code} for {base_id}")
        return None

    root = ET.fromstring(resp.content)
    ns = {"oai": "http://www.openarchives.org/OAI/2.0/", "raw": "http://arxiv.org/OAI/arXivRaw/"}
    record = root.find(".//raw:arXivRaw", ns)
    if record is None:
        # An <error code="idDoesNotExist"> or similar: nothing to use.
        return None

    def text_of(tag: str) -> Optional[str]:
        el = record.find(f"raw:{tag}", ns)
        return " ".join(el.text.split()) if el is not None and el.text else None

    versions = record.findall("raw:version", ns)
    # The last <version> is the latest revision, which is what an unversioned request
    # downloads; the first is v1, whose date gives the year.
    versioned_id = base_id
    if versions and versions[-1].attrib.get("version"):
        versioned_id = f"{base_id}{versions[-1].attrib['version']}"
    year = None
    if versions:
        first_date = versions[0].find("raw:date", ns)
        if first_date is not None and first_date.text:
            ym = re.search(r'\b(19\d\d|20\d\d)\b', first_date.text)
            if ym:
                year = ym.group(1)

    authors = [format_author_name(a) for a in _split_arxiv_raw_authors(text_of("authors") or "")]
    authors = [a for a in authors if a]

    return _build_arxiv_metadata(
        arxiv_id, versioned_id, text_of("title"), authors, year, text_of("doi"),
        text_of("journal-ref"), text_of("abstract") or "", None, "oai-pmh",
    )


def query_arxiv_full(arxiv_id: str) -> Optional[Dict[str, Any]]:
    """
    Fetches full arXiv metadata: the Atom API first, then OAI-PMH when the API refuses
    or errors. Returns None only when both fail.
    """
    for query in (_query_arxiv_atom, _query_arxiv_oai):
        try:
            result = query(arxiv_id)
            if result:
                return result
        except Exception as e:
            print(f"[-] arXiv query error ({query.__name__}): {e}")
    return None

def query_html_citation_tags(url: str, timeout: int = 8) -> Dict[str, Any]:
    """
    Scrapes Google Scholar citation meta tags from the webpage HTML.
    e.g. <meta name="citation_title" content="...">
         <meta name="citation_author" content="...">
         <meta name="citation_publication_date" content="...">
    """
    meta: Dict[str, Any] = {}
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        if resp.status_code == 200:
            # Skip non-HTML responses (e.g. direct PDF links) rather than feeding binary
            # bytes into BeautifulSoup.
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if content_type and not any(t in content_type for t in ("html", "xml", "text/plain")):
                return meta

            soup = BeautifulSoup(resp.text, "html.parser")
            
            # Title
            title_tag = soup.find("meta", attrs={"name": re.compile(r"^(?:citation_|dc\.)title$", re.I)})
            if title_tag and title_tag.get("content"):
                meta["title"] = title_tag["content"].strip()
                
            # Authors: prefer Highwire/Google Scholar citation_author tags and fall back
            # to Dublin Core only if absent, since many publishers emit both and combining
            # them duplicates every author.
            author_tags = soup.find_all("meta", attrs={"name": re.compile(r"^citation_author$", re.I)})
            if not author_tags:
                author_tags = soup.find_all("meta", attrs={"name": re.compile(r"^dc\.(?:creator|author)$", re.I)})
            authors = []
            seen_authors = set()
            for tag in author_tags:
                raw = (tag.get("content") or "").strip()
                if not raw:
                    continue
                formatted = format_author_name(raw)
                key = formatted.lower()
                if formatted and key not in seen_authors:
                    seen_authors.add(key)
                    authors.append(formatted)
            if authors:
                meta["authors"] = authors

            # Date / Year
            date_tag = soup.find("meta", attrs={"name": re.compile(r"^(?:citation_|dc\.)(?:publication_date|date)$", re.I)})
            if date_tag and date_tag.get("content"):
                ym = re.search(r'\b(19\d\d|20\d\d)\b', date_tag["content"])
                if ym:
                    meta["year"] = ym.group(1)

            # Journal
            journal_tag = soup.find("meta", attrs={"name": re.compile(r"^citation_journal_title$", re.I)})
            if journal_tag and journal_tag.get("content"):
                meta["journal"] = journal_tag["content"].strip()

            # DOI
            doi_tag = soup.find("meta", attrs={"name": re.compile(r"^(?:citation_|dc\.)doi$", re.I)})
            if doi_tag and doi_tag.get("content"):
                meta["doi"] = doi_tag["content"].strip()

            # PDF URL
            pdf_tag = soup.find("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.I)})
            if pdf_tag and pdf_tag.get("content"):
                meta["pdf_url"] = pdf_tag["content"].strip()
    except Exception as e:
        print(f"[-] HTML meta tags scrape error: {e}")
    return meta


def _merge_authoritative(metadata: Dict[str, Any], incoming: Dict[str, Any]) -> None:
    """
    Merges fields from an authoritative API response (arXiv, Crossref, OpenReview) into
    metadata without overwriting populated values with None or empty author lists.
    """
    for k, v in incoming.items():
        if v is None:
            continue
        if isinstance(v, list) and not v:
            continue
        metadata[k] = v


def query_openreview_full(url: str) -> Optional[Dict[str, Any]]:
    """
    Fetches bibliographic metadata from OpenReview's authenticated API (decision 0023)
    and normalizes author names into EndNote's 'Lastname, Firstname' format.
    """
    if not openreview_client.can_fetch(url):
        return None
    raw = openreview_client.fetch_metadata(url)
    if not raw:
        return None
    raw["authors"] = [format_author_name(a) for a in raw.get("authors", []) if a and a.strip()]
    return raw


def resolve_paper_metadata(url: str, title: str, report_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Main metadata resolution engine with multi-source waterfall:
    1. arXiv API (if arXiv URL/ID)
    2. Crossref API (if DOI in URL or arXiv response)
    3. OpenReview API (if openreview.net URL and private login is configured)
    4. Local report parsing fallback
    5. HTML citation meta tags (chaining discovered DOIs back to Crossref)
    6. Clean defaults (omits authors rather than fabricating 'Unknown Author')
    """
    metadata: Dict[str, Any] = {
        "title": title,
        "url": url,
        "authors": [],
        "journal": None,
        "year": None,
        "volume": None,
        "issue": None,
        "pages": None,
        "doi": None,
        "abstract": None,
        "ref_type": "Journal Article"
    }

    resolved = False
    tried_doi: Optional[str] = None

    # 1. Check arXiv
    arxiv_id = academic_api.extract_arxiv_id(url)
    if arxiv_id:
        # Kept even if both arXiv endpoints fail, so finalize_reference_fields can still
        # write 'arXiv preprint arXiv:<id>' instead of a bare 'arXiv preprint' (0025).
        metadata["arxiv_id"] = arxiv_id
        arxiv_data = query_arxiv_full(arxiv_id)
        if arxiv_data:
            _merge_authoritative(metadata, arxiv_data)
            # An unpublished preprint is fully described by arXiv. A published one only
            # has arXiv's free-text journal_ref, so it continues to Crossref for
            # structured journal/volume/issue/pages (see decision 0010).
            wants_crossref = bool(metadata.get("journal_ref")) and bool(metadata.get("doi"))
            if metadata.get("authors") and metadata.get("year") and not wants_crossref:
                resolved = True

    # 2. Check DOI via Crossref (also reached by published arXiv preprints above)
    if not resolved:
        doi = academic_api.extract_doi_from_url(url) or metadata.get("doi")
        if doi:
            tried_doi = doi
            crossref_data = query_crossref_full(doi)
            if crossref_data:
                _merge_authoritative(metadata, crossref_data)
                if metadata.get("authors") and metadata.get("year"):
                    resolved = True

    # 3. Check OpenReview authenticated API (avoids bot challenges and messy LLM prose)
    if not resolved:
        or_data = query_openreview_full(url)
        if or_data:
            _merge_authoritative(metadata, or_data)
            # Only mark resolved when real authors and year came back; double-blind
            # submissions without authors fall through to the local report fallback.
            if metadata.get("authors") and metadata.get("year"):
                resolved = True

    # 4. Fallback: Parse local report file if exists
    if not resolved and report_path:
        report_meta = extract_metadata_from_report(report_path)
        for k, v in report_meta.items():
            if not metadata.get(k) and v:
                metadata[k] = v

    # 5. Fallback: HTML meta tags if authors or journal still missing
    if not resolved and (not metadata.get("authors") or not metadata.get("journal")) \
            and url.startswith("http"):
        html_meta = query_html_citation_tags(url)
        for k, v in html_meta.items():
            if not metadata.get(k) and v:
                metadata[k] = v
        # If HTML meta tags revealed a DOI that was absent from the URL (e.g. Nature
        # article paths), chain to Crossref for complete structured metadata.
        discovered_doi = html_meta.get("doi")
        if discovered_doi and discovered_doi != tried_doi:
            crossref_data = query_crossref_full(discovered_doi)
            if crossref_data:
                _merge_authoritative(metadata, crossref_data)

    # Final sanity checks: leave authors empty when genuinely unresolvable so .enw
    # omits %A instead of importing 'Author, Unknown' into EndNote.
    if not metadata.get("title") or metadata.get("title") in ("Manual URL Analysis", "Untitled"):
        metadata["title"] = title

    return finalize_reference_fields(metadata, url)

def normalize_openreview_venue(venue: Optional[str]) -> Dict[str, Any]:
    """
    Maps an OpenReview venue label onto the name and reference type Google Scholar uses
    for that venue, driven by `openreview_venues` in url/reference_rules.json (decision 0025).

    Returns {"journal": str | None, "ref_type": str | None}; a None ref_type means
    "leave the type as it is". Examples:
      'NeurIPS 2026 poster'        -> Advances in Neural Information Processing Systems, Journal Article
      'ICLR 2026 Oral'             -> International Conference on Learning Representations, Conference Proceedings
      'Submitted to ICLR 2026'     -> no venue, Unpublished Work (never accepted)
      'NeurIPS 2025 Workshop on X' -> kept as written (a workshop is not the main proceedings)
      'CoRL 2025 Poster'           -> 'CoRL 2025', Conference Proceedings
    """
    rules = (load_reference_rules().get("openreview_venues") or {})
    text = " ".join((venue or "").split())
    if not text:
        return {"journal": None, "ref_type": None}

    def matches(patterns: List[str]) -> bool:
        return any(re.search(p, text, re.IGNORECASE) for p in patterns or [])

    # 1. Never accepted (submitted, withdrawn, rejected): cite as unpublished, no venue,
    #    so the paper is not presented as part of the conference's proceedings.
    if matches(rules.get("unpublished_patterns")):
        return {"journal": None, "ref_type": rules.get("unpublished_type") or "Unpublished Work"}

    default_type = rules.get("default_type") or "Conference Proceedings"

    # 2. Workshops and similar: keep the venue as written.
    if matches(rules.get("passthrough_patterns")):
        return {"journal": text, "ref_type": default_type}

    # 3. Known venues: Scholar's full name and type.
    for rule in rules.get("venues") or []:
        if re.search(rule.get("match", "(?!)"), text, re.IGNORECASE):
            return {"journal": rule["name"], "ref_type": rule.get("ref_type") or default_type}

    # 4. Unknown venue: drop presentation-format words ('poster', 'oral', ...) only.
    cleaned = text
    for word in rules.get("status_words") or []:
        cleaned = re.sub(word, "", cleaned, flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split()).strip(" -,;:")
    return {"journal": cleaned or text, "ref_type": default_type}


def finalize_reference_fields(metadata: Dict[str, Any], url: str) -> Dict[str, Any]:
    """
    Applies the reference rules that must hold however the metadata was resolved:
    the preprint journal string (arXiv or another preprint host), the host override for
    venues the APIs get wrong, OpenReview venue names, and validation of %0 against the
    importer's vocabulary.
    """
    rules = load_reference_rules()
    source_url = metadata.get("url") or url

    # A preprint with no journal yet: give it the "{venue} preprint {id}" journal string.
    # For arXiv this also covers the case where both arXiv endpoints failed: the ID taken
    # from the input URL still fills the string (0025), instead of a bare 'arXiv preprint'.
    if not metadata.get("journal"):
        arxiv_id = metadata.get("arxiv_id")
        if arxiv_id:
            preprint = build_preprint_journal(f"https://arxiv.org/abs/{arxiv_id}", arxiv_id=arxiv_id)
        else:
            preprint = build_preprint_journal(source_url, doi=metadata.get("doi"))
        if preprint:
            metadata["journal"] = preprint["journal"]
            if preprint.get("ref_type"):
                metadata["ref_type"] = preprint["ref_type"]

    # Host overrides only apply where Crossref did not supply a type, since a Crossref
    # type is specific to the work while an override is a venue-wide guess.
    override = lookup_host_entry(rules.get("host_overrides") or {}, source_url)
    if override and override.get("ref_type") and metadata.get("source") != "crossref":
        metadata["ref_type"] = override["ref_type"]

    # OpenReview venue labels ('NeurIPS 2026 poster') become the names and types Google
    # Scholar uses. Applied whether the venue came from the OpenReview API or the report.
    is_openreview = (metadata.get("source") == "openreview"
                     or normalize_host(source_url).endswith("openreview.net")
                     or normalize_host(url).endswith("openreview.net"))
    if is_openreview and metadata.get("source") != "crossref":
        venue = normalize_openreview_venue(metadata.get("journal"))
        if venue["ref_type"]:
            metadata["journal"] = venue["journal"]
            metadata["ref_type"] = venue["ref_type"]

    metadata["ref_type"] = validate_ref_type(
        metadata.get("ref_type"), context=normalize_host(source_url) or source_url
    )
    return metadata

def generate_enw_content(metadata: Dict[str, Any], pdf_local_path: Optional[str] = None) -> str:
    """
    Serializes metadata dictionary into standard EndNote Refer (.enw) format.
    If pdf_local_path is provided (or present in metadata["pdf_local_path"]),
    includes the %> tag so EndNote automatically attaches the PDF.

    The abstract (%X) and research notes (%< ) tags are deliberately not written:
    see decision 0010 and DE-004.
    """
    rules = load_reference_rules()
    lines = []

    # %0 Reference Type, validated against EndNote's vocabulary
    ref_type = validate_ref_type(metadata.get("ref_type"), context=metadata.get("url", ""))
    lines.append(f"%0 {ref_type}")

    # %T Title
    if metadata.get("title"):
        lines.append(f"%T {metadata['title']}")

    # %A Authors (one line per author)
    for author in metadata.get("authors", []):
        if author.strip():
            lines.append(f"%A {author.strip()}")

    # %J Journal Name for periodicals, %B Secondary Title for conference papers and
    # book sections. Never both: they are different EndNote fields (decision 0010).
    if metadata.get("journal"):
        secondary_title_types = rules.get("secondary_title_types") or []
        if ref_type in secondary_title_types:
            lines.append(f"%B {metadata['journal']}")
        else:
            lines.append(f"%J {metadata['journal']}")

    # %D Publication Year
    if metadata.get("year"):
        lines.append(f"%D {metadata['year']}")

    # %V Volume
    if metadata.get("volume"):
        lines.append(f"%V {metadata['volume']}")

    # %N Issue / Number
    if metadata.get("issue"):
        lines.append(f"%N {metadata['issue']}")

    # %P Pages
    if metadata.get("pages"):
        lines.append(f"%P {metadata['pages']}")

    # %R DOI
    if metadata.get("doi"):
        lines.append(f"%R {metadata['doi']}")

    # %U URL
    if metadata.get("url"):
        lines.append(f"%U {metadata['url']}")

    # %> File Attachments. This is the only attachment tag; %< is Research Notes and
    # writing the path there just polluted the field (DE-004).
    target_pdf = pdf_local_path or metadata.get("pdf_local_path")
    if target_pdf:
        lines.append(f"%> {target_pdf}")

    return "\n".join(lines) + "\n\n"

def generate_combined_enw(metadata_list: List[Dict[str, Any]]) -> str:
    """
    Generates a combined .enw file with multiple references for bulk import.
    """
    return "".join(generate_enw_content(m, m.get("pdf_local_path")) for m in metadata_list)
