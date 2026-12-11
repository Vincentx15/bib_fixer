"""Data structures and BibTeX parsing/serialization helpers."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import bibtexparser
from bibtexparser.bibdatabase import BibDatabase
from bibtexparser.bparser import BibTexParser
from bibtexparser.bwriter import BibTexWriter

# Preferred field display order when writing BibTeX entries
PREFERRED_FIELD_ORDER = [
    "title",
    "author",
    "editor",
    "journal",
    "journaltitle",
    "booktitle",
    "volume",
    "number",
    "pages",
    "year",
    "month",
    "publisher",
    "doi",
    "eprint",
    "archiveprefix",
    "primaryclass",
    "url",
    "isbn",
    "issn",
    "note",
]

# Preprint venue indicators
PREPRINT_VENUES = ("arxiv", "biorxiv", "medrxiv", "chemrxiv", "ssrn", "preprints")

DOI_PREFIX_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.IGNORECASE)
ARXIV_ID_RE = re.compile(
    r"(?:arxiv(?:\.org/(?:abs|pdf))?[:\s/]+)(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+/\d{7})",
    re.IGNORECASE,
)
BIORXIV_DOI_RE = re.compile(r"10\.1101/\d{4}\.\d{2}\.\d{2}\.\d+", re.IGNORECASE)
CITATION_KEY_EXTRA_RE = re.compile(r"^\s*Citation Key\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)


def normalize_doi(doi: str | None) -> str | None:
    """Normalize a DOI string by stripping URL prefixes, whitespace, and lowercasing."""
    if not doi:
        return None
    cleaned = doi.strip()
    cleaned = DOI_PREFIX_RE.sub("", cleaned)
    cleaned = cleaned.strip().rstrip(".,;}")
    if cleaned.lower().startswith("doi:"):
        cleaned = cleaned[4:].strip()
    return cleaned.lower() if cleaned and cleaned.startswith("10.") else None


def normalize_text(text: str | None) -> str:
    """Aggressive LaTeX-aware alphanumeric normalization for robust title comparison."""
    if not text:
        return ""
    # Replace common LaTeX dashes/specials before stripping commands
    s = text.replace("--", " ").replace("---", " ").replace("\\&", " and ")
    # Unwrap LaTeX commands with arguments: \textit{RNA} -> RNA, {\"u} -> u
    for _ in range(3):
        s_new = re.sub(r"\\[a-zA-Z]+\*?\{([^{}]*)\}", r"\1", s)
        s_new = re.sub(r"\\[\"'`^~=.uvHc]\{?([a-zA-Z])\}?", r"\1", s_new)
        if s_new == s:
            break
        s = s_new
    # Remove remaining braces and non-alphanumeric characters
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"[^a-zA-Z0-9]", "", s).lower()


def extract_arxiv_id(text: str | None) -> str | None:
    """Extract a normalized arXiv identifier (without version suffix) if present."""
    if not text:
        return None
    m = ARXIV_ID_RE.search(text)
    if not m:
        return None
    arxiv_id = m.group(1).lower()
    return re.sub(r"v\d+$", "", arxiv_id)


def extract_pinned_citekey(extra: str | None) -> str | None:
    """Extract Better BibTeX pinned `Citation Key: <key>` from a Zotero Extra field."""
    if not extra:
        return None
    m = CITATION_KEY_EXTRA_RE.search(extra)
    return m.group(1).strip() if m else None


def set_pinned_citekey(extra: str | None, citekey: str) -> str:
    """Insert or update `Citation Key: <key>` in a Zotero Extra field."""
    existing = (extra or "").strip()
    line = f"Citation Key: {citekey}"
    if CITATION_KEY_EXTRA_RE.search(existing):
        return CITATION_KEY_EXTRA_RE.sub(line, existing, count=1)
    return f"{line}\n{existing}".strip() if existing else line


@dataclass
class BibEntry:
    """Normalized representation of a single bibliographic entry."""

    key: str
    entry_type: str = "article"
    fields: dict[str, str] = field(default_factory=dict)
    zotero_key: str | None = None
    zotero_version: int | None = None
    zotero_extra: str | None = None
    collections: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def copy(self) -> "BibEntry":
        return copy.deepcopy(self)

    @property
    def title(self) -> str:
        return self.fields.get("title", "").strip()

    @property
    def norm_title(self) -> str:
        return normalize_text(self.title)

    @property
    def author(self) -> str:
        return self.fields.get("author", "").strip()

    @property
    def year(self) -> str:
        raw = self.fields.get("year") or self.fields.get("date") or ""
        m = re.search(r"\b(19|20)\d{2}\b", raw)
        return m.group(0) if m else raw.strip()

    @property
    def venue_field(self) -> str | None:
        for fname in ("journal", "journaltitle", "booktitle"):
            if self.fields.get(fname):
                return fname
        return None

    @property
    def venue(self) -> str:
        fname = self.venue_field
        return self.fields.get(fname, "").strip() if fname else ""

    @property
    def doi(self) -> str | None:
        direct = normalize_doi(self.fields.get("doi"))
        if direct:
            return direct
        # Fallback: check url or note for a DOI
        for fname in ("url", "note"):
            val = self.fields.get(fname, "")
            m = re.search(r"(10\.\d{4,9}/[^\s,;}\]]+)", val)
            if m:
                return normalize_doi(m.group(1))
        return None

    @property
    def arxiv_id(self) -> str | None:
        if self.fields.get("eprint"):
            ep = self.fields["eprint"].strip()
            if re.match(r"^(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+/\d{7})$", ep, re.IGNORECASE):
                return re.sub(r"v\d+$", "", ep.lower())
        for fname in ("journal", "journaltitle", "booktitle", "note", "url", "pages"):
            found = extract_arxiv_id(self.fields.get(fname))
            if found:
                return found
        return None

    @property
    def first_author_surname(self) -> str:
        if not self.author:
            return ""
        first = re.split(r"\s+and\s+", self.author, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if "," in first:
            surname = first.split(",", 1)[0]
        else:
            parts = first.split()
            surname = parts[-1] if parts else ""
        return normalize_text(surname)

    @property
    def has_truncated_authors(self) -> bool:
        return bool(
            re.search(r"\band\s+\{?others\}?\b|\bet\s+al\.?", self.author, re.IGNORECASE)
        )

    @property
    def is_preprint(self) -> bool:
        venue_l = normalize_text(self.venue)
        if any(p in venue_l for p in PREPRINT_VENUES):
            return True
        if self.doi and BIORXIV_DOI_RE.match(self.doi):
            return True
        if self.arxiv_id and not self.venue:
            return True
        return False

    @property
    def pinned_key(self) -> str | None:
        return extract_pinned_citekey(self.zotero_extra)

    def to_bibtex_dict(self) -> dict[str, str]:
        data: dict[str, str] = {"ID": self.key, "ENTRYTYPE": self.entry_type.lower()}
        for k, v in self.fields.items():
            if v is not None and str(v).strip() != "":
                data[k.lower()] = str(v).strip()
        return data

    @classmethod
    def from_bibtex_dict(cls, raw: dict[str, str]) -> "BibEntry":
        key = raw.get("ID", "").strip()
        entry_type = raw.get("ENTRYTYPE", "misc").strip().lower()
        fields = {
            k.lower(): _collapse_multiline(str(v))
            for k, v in raw.items()
            if k not in ("ID", "ENTRYTYPE") and str(v).strip() != ""
        }
        return cls(key=key, entry_type=entry_type, fields=fields)


def _collapse_multiline(value: str) -> str:
    """Collapse internal newlines and excessive whitespace in BibTeX field values."""
    return " ".join(value.replace("\r\n", "\n").split())


def load_bib_file(path: Path | str) -> list[BibEntry]:
    """Parse a `.bib` file into a list of `BibEntry` objects."""
    content = Path(path).read_text(encoding="utf-8")
    return parse_bibtex_string(content)


def parse_bibtex_string(content: str) -> list[BibEntry]:
    """Parse a BibTeX string into `BibEntry` objects, preserving casing and braces."""
    parser = BibTexParser(common_strings=True)
    parser.ignore_nonstandard_types = False
    parser.homogenize_fields = False
    db = bibtexparser.loads(content, parser=parser)
    return [BibEntry.from_bibtex_dict(e) for e in db.entries]


def format_bibtex(entries: Iterable[BibEntry]) -> str:
    """Serialize `BibEntry` objects into clean, consistently formatted BibTeX."""
    db = BibDatabase()
    db.entries = [e.to_bibtex_dict() for e in entries]

    writer = BibTexWriter()
    writer.indent = "  "
    writer.comma_first = False
    writer.order_entries_by = None  # Preserve input order
    writer.display_order = PREFERRED_FIELD_ORDER
    writer.add_trailing_comma = False
    return bibtexparser.dumps(db, writer=writer).strip() + "\n"


def save_bib_file(entries: Iterable[BibEntry], path: Path | str) -> None:
    """Write `BibEntry` objects to a `.bib` file."""
    Path(path).write_text(format_bibtex(entries), encoding="utf-8")
