"""BibTeX linter, cleaner, acronym protector, deduplicator, and diff utility."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from citations_handler.models import BibEntry, normalize_doi

DEFAULT_STRIP_FIELDS = frozenset(
    {
        "abstract",
        "annote",
        "bdsk-url-1",
        "bdsk-url-2",
        "date-added",
        "date-modified",
        "file",
        "keywords",
        "mendeley-groups",
        "urldate",
    }
)

# Common scientific/ML/RNA acronyms whose capitalization should be protected in BibTeX titles
DEFAULT_ACRONYMS = (
    "RNA",
    "DNA",
    "mRNA",
    "tRNA",
    "rRNA",
    "miRNA",
    "siRNA",
    "lncRNA",
    "snRNA",
    "snoRNA",
    "ncRNA",
    "3D",
    "2D",
    "1D",
    "NMR",
    "X-ray",
    "cryo-EM",
    "GNN",
    "GNNs",
    "CNN",
    "CNNs",
    "RNN",
    "RNNs",
    "LLM",
    "LLMs",
    "AI",
    "ML",
    "DL",
    "DFT",
    "MD",
    "QSAR",
    "PDB",
    "ESM",
    "SARS-CoV-2",
    "COVID-19",
    "HIV-1",
    "ATP",
    "GTP",
    "SELEX",
    "CLIP",
    "SHAPE",
    "DMS",
    "CRISPR",
    "Cas9",
    "AlphaFold",
    "AlphaFold2",
    "AlphaFold3",
    "RoseTTAFold",
    "Uni-Mol",
    "NeurIPS",
    "ICLR",
    "ICML",
)

UNESCAPED_AMP_RE = re.compile(r"(?<!\\)&")


def escape_latex_ampersand(text: str) -> str:
    """Escape bare `&` as `\\&` without double-escaping existing `\\&`."""
    return UNESCAPED_AMP_RE.sub(r"\\&", text)


def protect_title_acronyms(title: str, acronyms: Iterable[str] = DEFAULT_ACRONYMS) -> str:
    """Wrap known scientific/ML acronyms in `{...}` when not already inside braces."""
    if not title:
        return title

    # Build a set of acronyms for fast lookup (exact case)
    acro_pattern = re.compile(
        r"\b(" + "|".join(re.escape(a) for a in sorted(acronyms, key=len, reverse=True)) + r")\b"
    )

    # Walk the title tracking brace depth so we never double-brace tokens already inside {...}
    out: list[str] = []
    depth = 0
    buf: list[str] = []

    def flush_buf() -> None:
        if buf:
            chunk = "".join(buf)
            out.append(acro_pattern.sub(r"{\1}", chunk))
            buf.clear()

    for ch in title:
        if ch == "{":
            if depth == 0:
                flush_buf()
            depth += 1
            out.append(ch)
        elif ch == "}":
            depth = max(0, depth - 1)
            out.append(ch)
        else:
            if depth == 0:
                buf.append(ch)
            else:
                out.append(ch)
    flush_buf()
    return "".join(out)


def clean_entry(
    entry: BibEntry,
    strip_fields: frozenset[str] = DEFAULT_STRIP_FIELDS,
    protect_acronyms: bool = True,
) -> BibEntry:
    """Lint and normalize a single `BibEntry`."""
    cleaned = entry.copy()
    new_fields: dict[str, str] = {}

    for k, v in cleaned.fields.items():
        kl = k.lower()
        if kl in strip_fields:
            continue
        val = " ".join(v.split())
        if not val:
            continue
        if kl == "doi":
            norm_doi = normalize_doi(val)
            val = norm_doi if norm_doi else val
        elif kl == "title":
            val = escape_latex_ampersand(val)
            if protect_acronyms:
                val = protect_title_acronyms(val)
        elif kl in ("journal", "journaltitle", "booktitle", "publisher"):
            val = escape_latex_ampersand(val)
        new_fields[kl] = val

    # Drop bogus bioRxiv Google Scholar page ranges like "2024--03" or "2025-11"
    if cleaned.is_preprint and "pages" in new_fields:
        if re.fullmatch(r"(19|20)\d{2}[-–—]{1,2}\d{2}", new_fields["pages"]):
            del new_fields["pages"]

    cleaned.fields = new_fields
    return cleaned


@dataclass
class DeduplicationResult:
    entries: list[BibEntry]
    removed_duplicates: list[tuple[str, str]] = field(default_factory=list)  # (removed_key, kept_key)


def deduplicate_entries(entries: Iterable[BibEntry]) -> DeduplicationResult:
    """Remove duplicate entries by exact citekey, DOI, or normalized title, keeping the first key."""
    kept: list[BibEntry] = []
    seen_keys: dict[str, BibEntry] = {}
    seen_dois: dict[str, BibEntry] = {}
    seen_titles: dict[str, BibEntry] = {}
    removed: list[tuple[str, str]] = []

    for entry in entries:
        dup_of: BibEntry | None = None
        if entry.key in seen_keys:
            dup_of = seen_keys[entry.key]
        elif entry.doi and entry.doi in seen_dois:
            dup_of = seen_dois[entry.doi]
        elif entry.norm_title and entry.norm_title in seen_titles:
            dup_of = seen_titles[entry.norm_title]

        if dup_of is not None:
            removed.append((entry.key, dup_of.key))
            continue

        kept.append(entry)
        seen_keys[entry.key] = entry
        if entry.doi:
            seen_dois[entry.doi] = entry
        if entry.norm_title:
            seen_titles[entry.norm_title] = entry

    return DeduplicationResult(entries=kept, removed_duplicates=removed)


@dataclass
class EntryDiff:
    key: str
    changed_fields: dict[str, tuple[str | None, str | None]]  # field -> (old, new)


@dataclass
class BibDiff:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    modified: list[EntryDiff] = field(default_factory=list)
    unchanged: int = 0


def diff_entries(old_entries: Iterable[BibEntry], new_entries: Iterable[BibEntry]) -> BibDiff:
    """Compute a structured field-level diff between two lists of BibTeX entries keyed by citekey."""
    old_map = {e.key: e for e in old_entries}
    new_map = {e.key: e for e in new_entries}
    diff = BibDiff()

    for key in old_map:
        if key not in new_map:
            diff.removed.append(key)

    for key, new_e in new_map.items():
        if key not in old_map:
            diff.added.append(key)
            continue
        old_e = old_map[key]
        changes: dict[str, tuple[str | None, str | None]] = {}
        all_fields = sorted(set(old_e.fields) | set(new_e.fields))
        if old_e.entry_type != new_e.entry_type:
            changes["@type"] = (old_e.entry_type, new_e.entry_type)
        for fname in all_fields:
            ov = old_e.fields.get(fname)
            nv = new_e.fields.get(fname)
            if ov != nv:
                changes[fname] = (ov, nv)
        if changes:
            diff.modified.append(EntryDiff(key=key, changed_fields=changes))
        else:
            diff.unchanged += 1

    return diff
