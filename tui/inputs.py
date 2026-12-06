"""
Input parsing and URL helpers for the Scholar Summary TUI.

Handles multi-line Custom Review submissions (mixing HTTP(S) URLs and local
PDF disk paths, including macOS Terminal drag-and-drop quoting and `~`), as
well as constructing browser-openable PDF links for blocked ACM papers.
"""
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List
from urllib.parse import unquote, urlparse

# Matches ACM Digital Library article/PDF URLs so the Failed & Skipped tab can
# open the direct PDF link in the user's browser for manual download (0020).
_ACM_DOI_RE = re.compile(r"dl\.acm\.org/doi/(?:(?:abs|full|epdf|pdf)/)?(10\.\d{4,9}/[^\s?#]+)", re.IGNORECASE)


@dataclass
class ParsedCustomInput:
    """Validated custom review items ready for `start_paper_run`, plus any errors."""

    papers: List[Dict[str, str]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def strip_shell_path(raw: str) -> str:
    """
    Normalizes a local path pasted or dragged into a terminal input:
    - strips surrounding whitespace
    - removes matching single or double quotes
    - unescapes shell backslash-escaped spaces/metacharacters when unquoted
    """
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    # Unescape common macOS Terminal drag-and-drop escapes (e.g. `\ `, `\(`, `\)`).
    return re.sub(r"\\([ ()'\"&\[\]])", r"\1", text)


def _looks_like_pdf(path: Path) -> bool:
    """True if the file has a .pdf extension or starts with the %PDF magic header."""
    if path.suffix.lower() == ".pdf":
        return True
    try:
        with path.open("rb") as fh:
            return fh.read(4) == b"%PDF"
    except OSError:
        return False


def parse_custom_inputs(raw_text: str) -> ParsedCustomInput:
    """
    Parses a multi-line string of URLs and/or local PDF paths into paper dicts
    compatible with `backend.services.start_paper_run`.

    All custom entries set `force="true"` so the relevance pre-filter gate is
    always bypassed for papers the user explicitly selected. Duplicate URLs or
    resolved paths are ignored while preserving input order.
    """
    result = ParsedCustomInput()
    seen: set[str] = set()

    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # 1. HTTP(S) web URLs
        if line.lower().startswith(("http://", "https://")):
            parsed = urlparse(line)
            if not parsed.netloc:
                result.errors.append(f"Line {line_no}: invalid URL '{line}'")
                continue
            if line not in seen:
                seen.add(line)
                result.papers.append({"title": "", "url": line, "force": "true"})
            continue

        # 2. Local disk path (either `file://...` or plain/quoted filesystem path)
        if line.lower().startswith("file://"):
            raw_path = line[7:]
            candidate = Path(raw_path).expanduser()
            if not candidate.exists():
                candidate = Path(unquote(raw_path)).expanduser()
        else:
            candidate = Path(strip_shell_path(line)).expanduser()

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            result.errors.append(f"Line {line_no}: invalid path '{line}' ({exc})")
            continue

        if not resolved.exists():
            result.errors.append(f"Line {line_no}: file not found '{resolved}'")
            continue
        if not resolved.is_file():
            result.errors.append(f"Line {line_no}: not a file '{resolved}'")
            continue
        if not _looks_like_pdf(resolved):
            result.errors.append(f"Line {line_no}: not a PDF file '{resolved.name}'")
            continue

        file_url = f"file://{resolved}"
        if file_url not in seen:
            seen.add(file_url)
            result.papers.append({"title": "", "url": file_url, "force": "true"})

    return result


def openable_url_for_paper(url: str) -> str:
    """
    Returns the best URL to open in the user's browser for a failed/skipped paper.
    ACM links are rewritten directly to `/doi/pdf/<DOI>` so the user can save the
    PDF to Downloads and trigger Scan Downloads (decision 0020).
    """
    if not url:
        return ""
    match = _ACM_DOI_RE.search(url)
    if match:
        return f"https://dl.acm.org/doi/pdf/{match.group(1)}"
    return url
