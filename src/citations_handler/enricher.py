"""Metadata enrichment and preprint-to-published upgrader via Crossref and OpenAlex."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from rapidfuzz import fuzz

from citations_handler.models import (
    BIORXIV_DOI_RE,
    PREPRINT_VENUES,
    BibEntry,
    normalize_doi,
    normalize_text,
)


@dataclass
class EnrichmentProposal:
    original: BibEntry
    enriched: BibEntry
    changes: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    source: str = ""
    is_preprint_upgrade: bool = False


def _is_preprint_venue(venue: str | None, doi: str | None) -> bool:
    norm = normalize_text(venue)
    if any(p in norm for p in PREPRINT_VENUES):
        return True
    if doi and BIORXIV_DOI_RE.match(doi):
        return True
    return False


def _format_crossref_authors(authors: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for a in authors:
        family = (a.get("family") or "").strip()
        given = (a.get("given") or "").strip()
        if family and given:
            parts.append(f"{family}, {given}")
        elif family:
            parts.append(family)
        elif a.get("name"):
            parts.append(str(a["name"]).strip())
    return " and ".join(parts)


def _format_openalex_authors(authorships: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for a in authorships:
        display = (a.get("author") or {}).get("display_name") or ""
        display = display.strip()
        if not display:
            continue
        tokens = display.split()
        if len(tokens) >= 2:
            parts.append(f"{tokens[-1]}, {' '.join(tokens[:-1])}")
        else:
            parts.append(display)
    return " and ".join(parts)


def _extract_crossref_year(msg: dict[str, Any]) -> str:
    for key in ("published-print", "published-online", "issued", "created"):
        parts = (msg.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            return str(parts[0][0])
    return ""


def _parse_crossref_work(msg: dict[str, Any]) -> dict[str, str] | None:
    titles = msg.get("title") or []
    title = titles[0].strip() if titles else ""
    if not title:
        return None
    doi = normalize_doi(msg.get("DOI"))
    containers = msg.get("container-title") or []
    journal = containers[0].strip() if containers else ""
    authors = _format_crossref_authors(msg.get("author") or [])
    year = _extract_crossref_year(msg)
    work_type = (msg.get("type") or "").lower()

    out: dict[str, str] = {"title": title}
    if authors:
        out["author"] = authors
    if journal:
        out["journal"] = journal
    if doi:
        out["doi"] = doi
    if year:
        out["year"] = year
    if msg.get("volume"):
        out["volume"] = str(msg["volume"]).strip()
    if msg.get("issue"):
        out["number"] = str(msg["issue"]).strip()
    if msg.get("page"):
        out["pages"] = str(msg["page"]).strip().replace("-", "--")
        out["pages"] = re.sub(r"-{3,}", "--", out["pages"])
    if msg.get("publisher"):
        out["publisher"] = str(msg["publisher"]).strip()
    out["_type"] = work_type

    # Crossref bioRxiv/medRxiv preprints often link directly to the published DOI via relation
    relations = msg.get("relation") or {}
    preprint_of = relations.get("is-preprint-of") or []
    for rel in preprint_of:
        if rel.get("id-type") == "doi" and rel.get("id"):
            rel_doi = normalize_doi(rel["id"])
            if rel_doi:
                out["_published_doi"] = rel_doi
                break

    return out


def _parse_openalex_work(work: dict[str, Any]) -> dict[str, str] | None:
    title = (work.get("title") or "").strip()
    if not title:
        return None
    doi = normalize_doi(work.get("doi"))
    loc = work.get("primary_location") or {}
    source = loc.get("source") or {}
    journal = (source.get("display_name") or "").strip()
    authors = _format_openalex_authors(work.get("authorships") or [])
    year = str(work.get("publication_year") or "")
    biblio = work.get("biblio") or {}

    out: dict[str, str] = {"title": title}
    if authors:
        out["author"] = authors
    if journal:
        out["journal"] = journal
    if doi:
        out["doi"] = doi
    if year:
        out["year"] = year
    if biblio.get("volume"):
        out["volume"] = str(biblio["volume"]).strip()
    if biblio.get("issue"):
        out["number"] = str(biblio["issue"]).strip()
    fp = biblio.get("first_page")
    lp = biblio.get("last_page")
    if fp and lp and fp != lp:
        out["pages"] = f"{fp}--{lp}"
    elif fp:
        out["pages"] = str(fp)
    out["_type"] = (work.get("type") or "").lower()
    return out


def _first_surname(author_str: str) -> str:
    if not author_str:
        return ""
    first = re.split(r"\s+and\s+", author_str, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    surname = first.split(",", 1)[0] if "," in first else (first.split()[-1] if first.split() else "")
    return normalize_text(surname)


def _candidate_matches_entry(entry: BibEntry, cand: dict[str, str], min_score: float = 92.0) -> bool:
    c_title = normalize_text(cand.get("title"))
    if not entry.norm_title or not c_title:
        return False
    score = float(fuzz.ratio(entry.norm_title, c_title))
    if score < min_score:
        return False

    # Require author surname agreement unless title similarity is extremely high
    e_surname = entry.first_author_surname
    c_surname = _first_surname(cand.get("author", ""))
    if e_surname and c_surname and e_surname != c_surname and score < 97.5:
        return False
    return True


def needs_enrichment(entry: BibEntry) -> bool:
    """Return True if an entry is a preprint, has truncated authors, or lacks a DOI."""
    return bool(entry.is_preprint or entry.has_truncated_authors or not entry.doi)


class MetadataEnricher:
    """Queries Crossref and OpenAlex to enrich entries and upgrade preprints."""

    def __init__(self, mailto: str | None = None, timeout: float = 12.0) -> None:
        self.mailto = mailto
        self.timeout = timeout
        self._headers = {
            "User-Agent": (
                f"citations-handler/0.2.0 (mailto:{mailto})"
                if mailto
                else "citations-handler/0.2.0"
            )
        }

    def _get_json(
        self, client: httpx.Client, url: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        for attempt in range(2):
            try:
                resp = client.get(url, params=params)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code not in (429, 500, 502, 503, 504):
                    return None
            except httpx.HTTPError:
                if attempt == 1:
                    return None
        return None

    def _fetch_crossref_by_doi(self, doi: str, client: httpx.Client) -> dict[str, str] | None:
        data = self._get_json(client, f"https://api.crossref.org/works/{doi}")
        if data:
            return _parse_crossref_work(data.get("message", {}))
        return None

    def _search_crossref(self, entry: BibEntry, client: httpx.Client) -> list[dict[str, str]]:
        if not entry.title:
            return []
        params: dict[str, Any] = {"query.title": entry.title, "rows": 5}
        if entry.first_author_surname:
            params["query.author"] = entry.first_author_surname
        data = self._get_json(client, "https://api.crossref.org/works", params=params)
        if not data:
            return []
        items = data.get("message", {}).get("items", [])
        parsed = [_parse_crossref_work(it) for it in items]
        return [p for p in parsed if p is not None]

    def _search_openalex(self, entry: BibEntry, client: httpx.Client) -> list[dict[str, str]]:
        if not entry.title:
            return []
        params: dict[str, Any] = {"search": entry.title, "per-page": 5}
        if self.mailto:
            params["mailto"] = self.mailto
        data = self._get_json(client, "https://api.openalex.org/works", params=params)
        if not data:
            return []
        items = data.get("results", [])
        parsed = [_parse_openalex_work(it) for it in items]
        return [p for p in parsed if p is not None]

    def enrich_entry(
        self, entry: BibEntry, client: httpx.Client | None = None
    ) -> EnrichmentProposal | None:
        """Attempt to enrich a single entry; returns an `EnrichmentProposal` if improvements exist."""
        close_client = client is None
        http = client or httpx.Client(timeout=self.timeout, headers=self._headers)
        try:
            candidates: list[tuple[str, dict[str, str]]] = []

            # 1. Exact DOI lookup (including bioRxiv/medRxiv DOIs to follow `is-preprint-of`)
            if entry.doi:
                cr = self._fetch_crossref_by_doi(entry.doi, http)
                if cr:
                    candidates.append(("crossref-doi", cr))
                    pub_doi = cr.get("_published_doi")
                    if pub_doi:
                        pub_work = self._fetch_crossref_by_doi(pub_doi, http)
                        if pub_work:
                            candidates.append(("crossref-preprint-link", pub_work))

            # 2. Title search in Crossref and OpenAlex (essential for preprints & missing DOIs)
            if not candidates or entry.is_preprint or entry.has_truncated_authors:
                for cr in self._search_crossref(entry, http):
                    if _candidate_matches_entry(entry, cr):
                        candidates.append(("crossref", cr))
                        pub_doi = cr.get("_published_doi")
                        if pub_doi:
                            pub_work = self._fetch_crossref_by_doi(pub_doi, http)
                            if pub_work:
                                candidates.append(("crossref-preprint-link", pub_work))
                for oa in self._search_openalex(entry, http):
                    if _candidate_matches_entry(entry, oa):
                        candidates.append(("openalex", oa))

            if not candidates:
                return None

            # Rank candidates: prefer published non-preprint journal articles with DOI & full authors
            def rank(item: tuple[str, dict[str, str]]) -> tuple[int, int, int, int, int]:
                src, c = item
                is_prep = _is_preprint_venue(c.get("journal"), c.get("doi"))
                work_type = c.get("_type", "")
                is_article = 1 if work_type in ("journal-article", "article", "proceedings-article") else 0
                has_doi = 1 if c.get("doi") else 0
                has_vol_pages = (1 if c.get("volume") else 0) + (1 if c.get("pages") else 0)
                prefer_cr = 1 if src.startswith("crossref") else 0
                return (0 if is_prep else 1, is_article, has_doi, has_vol_pages, prefer_cr)

            best_source, best = max(candidates, key=rank)
            best_is_preprint = _is_preprint_venue(best.get("journal"), best.get("doi"))

            return self._build_proposal(entry, best, best_source, best_is_preprint)
        finally:
            if close_client:
                http.close()

    def _build_proposal(
        self,
        entry: BibEntry,
        cand: dict[str, str],
        source: str,
        cand_is_preprint: bool,
    ) -> EnrichmentProposal | None:
        updated = entry.copy()
        changes: dict[str, tuple[str | None, str | None]] = {}
        reasons: list[str] = []
        is_upgrade = False

        # Case A: Upgrade preprint -> peer-reviewed publication
        if entry.is_preprint and not cand_is_preprint and cand.get("journal"):
            # Sanity check on year (published version shouldn't be way earlier than preprint)
            if entry.year.isdigit() and cand.get("year", "").isdigit():
                if int(cand["year"]) < int(entry.year) - 1:
                    return None
            is_upgrade = True
            reasons.append(f"Preprint upgraded to {cand['journal']}")
            vfield = entry.venue_field or "journal"
            for fname in ("journal", "volume", "number", "pages", "year", "publisher", "doi"):
                new_val = cand.get(fname)
                if not new_val:
                    continue
                target_field = vfield if fname == "journal" else fname
                old_val = updated.fields.get(target_field)
                if old_val != new_val:
                    updated.fields[target_field] = new_val
                    changes[target_field] = (old_val, new_val)
            # Clear bogus preprint page numbers if published version lacks pages
            if not cand.get("pages") and "pages" in updated.fields:
                if re.fullmatch(r"(19|20)\d{2}[-–—]{1,2}\d{2}", updated.fields["pages"]):
                    changes["pages"] = (updated.fields.pop("pages"), None)

        # Case B: Backfill missing metadata (DOI, volume, number, pages)
        if not entry.doi and cand.get("doi"):
            old_val = updated.fields.get("doi")
            if old_val != cand["doi"]:
                updated.fields["doi"] = cand["doi"]
                changes["doi"] = (old_val, cand["doi"])
                reasons.append("Added DOI")

        if not is_upgrade and not cand_is_preprint:
            for fname in ("volume", "number", "pages"):
                if not updated.fields.get(fname) and cand.get(fname):
                    updated.fields[fname] = cand[fname]
                    changes[fname] = (None, cand[fname])
                    reasons.append(f"Added {fname}")

        # Case C: Fix truncated authors (`and {others}` / `et al.`)
        if entry.has_truncated_authors and cand.get("author"):
            if "others" not in cand["author"].lower():
                old_auth = updated.fields.get("author")
                updated.fields["author"] = cand["author"]
                changes["author"] = (old_auth, cand["author"])
                reasons.append("Repaired truncated author list")

        if not changes:
            return None

        return EnrichmentProposal(
            original=entry,
            enriched=updated,
            changes=changes,
            reasons=reasons,
            source=source,
            is_preprint_upgrade=is_upgrade,
        )

    def enrich_entries(
        self,
        entries: list[BibEntry],
        only_needed: bool = True,
        on_progress: Any = None,
    ) -> list[EnrichmentProposal]:
        """Enrich a list of entries, returning proposals for entries with improvements."""
        proposals: list[EnrichmentProposal] = []
        with httpx.Client(timeout=self.timeout, headers=self._headers) as client:
            for idx, entry in enumerate(entries):
                if on_progress:
                    on_progress(idx + 1, len(entries), entry)
                if only_needed and not needs_enrichment(entry):
                    continue
                proposal = self.enrich_entry(entry, client=client)
                if proposal is not None:
                    proposals.append(proposal)
        return proposals
