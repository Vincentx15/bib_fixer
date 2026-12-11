"""Multi-stage bibliographic entry matching engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from rapidfuzz import fuzz

from citations_handler.models import BibEntry


@dataclass
class MatchResult:
    reference: BibEntry
    method: str  # "doi" | "arxiv" | "exact_title" | "fuzzy_title"
    score: float


class ReferenceIndex:
    """Fast lookup index over a reference library (e.g., Zotero entries)."""

    def __init__(self, entries: Iterable[BibEntry]) -> None:
        self.entries: list[BibEntry] = list(entries)
        self._by_doi: dict[str, BibEntry] = {}
        self._by_arxiv: dict[str, BibEntry] = {}
        self._by_norm_title: dict[str, list[BibEntry]] = {}
        self._by_pinned_key: dict[str, BibEntry] = {}

        for entry in self.entries:
            if entry.doi:
                # Prefer published (non-preprint) entry if duplicate DOI exists
                existing = self._by_doi.get(entry.doi)
                if existing is None or (existing.is_preprint and not entry.is_preprint):
                    self._by_doi[entry.doi] = entry
            if entry.arxiv_id:
                existing = self._by_arxiv.get(entry.arxiv_id)
                if existing is None or (existing.is_preprint and not entry.is_preprint):
                    self._by_arxiv[entry.arxiv_id] = entry
            if entry.norm_title:
                self._by_norm_title.setdefault(entry.norm_title, []).append(entry)
            if entry.pinned_key:
                self._by_pinned_key[entry.pinned_key] = entry

    @staticmethod
    def _pick_best(candidates: list[BibEntry]) -> BibEntry:
        """Among identical-title candidates, prefer published > has DOI > more fields."""
        return max(
            candidates,
            key=lambda e: (
                0 if e.is_preprint else 1,
                1 if e.doi else 0,
                0 if e.has_truncated_authors else 1,
                len(e.fields),
            ),
        )

    def match(self, query: BibEntry, fuzzy_threshold: float = 92.0) -> MatchResult | None:
        """Find the best reference match for `query` using staged matching."""
        # Stage 1: Exact DOI match
        if query.doi and query.doi in self._by_doi:
            return MatchResult(reference=self._by_doi[query.doi], method="doi", score=100.0)

        # Stage 2: Exact arXiv ID match
        if query.arxiv_id and query.arxiv_id in self._by_arxiv:
            return MatchResult(reference=self._by_arxiv[query.arxiv_id], method="arxiv", score=100.0)

        # Stage 3: Exact normalized title match
        q_title = query.norm_title
        if q_title and q_title in self._by_norm_title:
            best = self._pick_best(self._by_norm_title[q_title])
            return MatchResult(reference=best, method="exact_title", score=100.0)

        # Stage 4: Fuzzy title match with sanity check (author surname or year)
        if not q_title or len(q_title) < 12:
            return None

        best_entry: BibEntry | None = None
        best_score = 0.0
        q_surname = query.first_author_surname
        q_year = query.year

        for candidate in self.entries:
            c_title = candidate.norm_title
            if not c_title or len(c_title) < 12:
                continue
            # Quick length filter to avoid wasteful fuzzy comparisons
            if abs(len(q_title) - len(c_title)) / max(len(q_title), len(c_title)) > 0.25:
                continue

            score = float(fuzz.ratio(q_title, c_title))
            if score < fuzzy_threshold:
                continue

            # Sanity check: require high confidence (>=96) OR matching surname/year
            surname_ok = bool(q_surname and candidate.first_author_surname and q_surname == candidate.first_author_surname)
            year_ok = bool(q_year and candidate.year and abs(int(q_year) - int(candidate.year)) <= 1) if (q_year.isdigit() and candidate.year.isdigit()) else False

            if score >= 96.0 or surname_ok or year_ok:
                if score > best_score:
                    best_score = score
                    best_entry = candidate

        if best_entry is not None:
            return MatchResult(reference=best_entry, method="fuzzy_title", score=round(best_score, 1))

        return None


def find_duplicates(entries: Iterable[BibEntry]) -> list[list[BibEntry]]:
    """Group duplicate entries within a single collection by DOI or normalized title."""
    groups_by_key: dict[str, list[BibEntry]] = {}
    for entry in entries:
        ident = (
            f"doi:{entry.doi}"
            if entry.doi
            else (f"title:{entry.norm_title}" if entry.norm_title else None)
        )
        if not ident:
            continue
        groups_by_key.setdefault(ident, []).append(entry)
    return [grp for grp in groups_by_key.values() if len(grp) > 1]
